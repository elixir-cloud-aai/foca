# `jobs`

Background tasks with [Celery](https://docs.celeryq.dev/), using
[RabbitMQ](https://www.rabbitmq.com/) as message broker.

```yaml
jobs:
  host: rabbitmq
  port: 5672
  backend: rpc://
  include:
    - my_app.tasks.my_task_1
    - my_app.tasks.my_task_2
```

This config attaches the `rabbitmq` broker host running on port `5672` and
registers the tasks found in modules `my_task_1` and `my_task_2`.

To pass credentials or use TLS, set the broker URL via environment variable
`CELERY_BROKER_URL` (for example, `amqps://user:password@rabbitmq:5671//`), which
takes precedence over `jobs.host` and `jobs.port`. Likewise,
`CELERY_RESULT_BACKEND` takes precedence over `jobs.backend`. Both are logged
without credentials, and can also [come from
files](index.md#environment-variables), through `CELERY_BROKER_URL_FILE` and
`CELERY_RESULT_BACKEND_FILE`. `jobs.backend` can hold credentials, too, so it's a
`SecretStr`, read with `.get_secret_value()`. On Kubernetes, the [Helm library chart](../helm-chart.md)
can deploy a worker and a RabbitMQ broker, and sets both variables from a
Secret.

Create the Celery app in your worker entry point with
`Foca.create_celery_app()`; tasks run in the app context, so they can use
[`get_config()`](index.md#accessing-the-configuration):

```python
from foca import Foca

celery_app = Foca(config_file="my_app/config.yaml").create_celery_app()
```

## Periodic jobs

`periodic` sets jobs that [Celery
beat](https://docs.celeryq.dev/en/stable/userguide/periodic-tasks.html) starts, by
name, with either `every` (seconds, at most ten years) or `cron` (fields of
[`crontab`](https://docs.celeryq.dev/en/stable/userguide/periodic-tasks.html#crontab-schedules),
`*` by default):

```yaml
jobs:
  include:
    - my_app.tasks
  periodic:
    resume-tasks:
      task: my_app.tasks.resume
      every: 60
    clean-up:
      task: my_app.tasks.clean_up
      cron:
        minute: "0"
        hour: "3"
      kwargs:
        retention_days: 30
      options:
        expires: 3600
```

Invalid fields, and dates that never occur (for example, 31 February), stop
`Foca.create_celery_app()`. The schedule takes effect in a beat process, which FOCA doesn't start. Run exactly
one, or jobs start several times: `celery -A my_app.worker beat`, or `celery -A
my_app.worker worker --beat` if a single worker runs. Beat keeps its state in a file,
so point `--schedule` to a writable path on read-only file systems. The [Helm library
chart](../helm-chart.md) doesn't deploy it yet: run it in a Deployment of its own, with
one replica.

## Startup checks

`Foca.create_celery_app()` runs the checks of `Foca.create_app()` that only depend on
the configuration of access control (groups, admins, opt-in roles), and stops with an
error or warns as the app does. Workers don't register API specifications or serve the
service info, so checks of those, and of service info fields computed at runtime, stay
with the app.

## MongoDB in workers

PyMongo clients [must not be used across
forks](https://dochub.mongodb.org/core/pymongo-fork-deadlock), and a worker
forks its pool processes after `Foca.create_celery_app()` has created the
client and the configured indexes. So with Celery's default `prefork` pool, FOCA
replaces the client just before the worker starts its pool, and again in each
pool process when it starts. The new clients connect on first use.

Get collections when you need them, for example, with
[`get_collection()`](index.md#accessing-the-configuration) in a task. Clients,
databases and collections kept from earlier (for example, in a module-level variable,
or in a handler of `worker_process_init` that runs before FOCA's) belong to a
closed client, and using them raises `pymongo.errors.InvalidOperation`. This
also holds for what an app keeps from its client if a worker starts in its
process (for example, `celery.contrib.testing.worker.start_worker` in tests); see
[Migrating to 0.21.0](../migration-0.21.md).

## Worker shutdown

Workers get a `SIGTERM` when they are stopped, for example, on every rollout of a
Deployment. Without further settings, this can lose tasks, so decide what
your tasks need before you run them in production. FOCA changes none of
Celery's defaults.

On `SIGTERM`, a worker shuts down warmly: it stops taking new tasks, waits for
the running tasks to finish, and then exits. Messages it has fetched but not
acknowledged go back to the queue. If the running tasks take longer than the
platform allows (on Kubernetes, `terminationGracePeriodSeconds`), the worker
gets a `SIGKILL`.

By default, Celery acknowledges a task just before running it, so a task
that is killed is lost: the broker won't deliver it again. These settings
change that:

| Setting | Default | Effect |
|---|---|---|
| `task_acks_late` | `False` | Acknowledge after the task ran, so that the broker delivers it again if the worker's connection is lost before the acknowledgment |
| `task_reject_on_worker_lost` | `False` | With `task_acks_late`, put the task back on the queue if the process running it dies (by default, it is acknowledged and marked as failed) |
| `worker_prefetch_multiplier` | `4` | Messages each worker process fetches ahead; `1` suits long tasks, as fewer tasks then wait behind a running one, but see [Scheduled tasks and prefetch](#scheduled-tasks-and-prefetch) |

`jobs` has no field for these settings. Set them on the app that
`Foca.create_celery_app()` returns, in your worker entry point:

```python
from foca import Foca

celery_app = Foca(config_file="my_app/config.yaml").create_celery_app()
celery_app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
)
```

With these settings, tasks run **at least once** instead of at most once, so:

- **Tasks must be idempotent.** A task that was killed halfway runs again from
  the start, possibly after it had already done part of its work. Tasks that
  aren't safe to repeat (for example, that charge for or submit something) should
  stay with the defaults, or record their progress and check it first.
- **A task that kills its worker runs again and again.** With
  `task_reject_on_worker_lost`, a task that runs out of memory, for example,
  goes back to the queue each time. Bound this, for example, with a [delivery
  limit](https://www.rabbitmq.com/docs/quorum-queues#poison-message-handling),
  which needs a quorum queue; Celery declares classic queues by default.
- **Long tasks need a longer broker timeout.** RabbitMQ closes the channel of
  a consumer that hasn't acknowledged a message for 30 minutes by default
  ([`consumer_timeout`](https://www.rabbitmq.com/docs/consumers#acknowledgement-timeout)),
  which delivers the task again. Raise it above your longest task.

Set the grace period above the time your longest task takes, or accept that
such tasks are killed on rollouts. With the [Helm library
chart](../helm-chart.md), it is `worker.terminationGracePeriodSeconds`
(default: 30 seconds). A worker must get the signal itself: start it directly
(for example, `command: [celery, --app, my_app.worker:celery_app, worker]`), not through a
shell that doesn't pass signals on.

## Scheduled tasks and prefetch

A task sent with `countdown` or `eta` (for example, a poll that schedules its
successor) is delivered to a worker at once, and the worker holds the
message, unacknowledged, until the task is due. A worker reserves at most
concurrency x `worker_prefetch_multiplier` messages per consumer (a worker
that consumes several queues has one consumer, and window, per queue). With
RabbitMQ 3, Celery
widened this window for each held task. With RabbitMQ 4, it can't (kombu
uses per-consumer prefetch limits, and a changed limit applies only to
consumers created later), so held tasks use up the window: once they fill
it, every other task, also new ones, waits in the queue until a held task is
due. With the multiplier `1` recommended above and 2 processes, two
scheduled tasks are enough. Apps that schedule tasks have two options:

- **Size the window.** Set the multiplier so that concurrency x multiplier
  exceeds the number of scheduled tasks a worker holds at once, but not far
  beyond: a held message stays unacknowledged until it ran, and RabbitMQ
  closes the channel of a consumer that holds one for longer than
  `consumer_timeout` (30 minutes by default), which returns all of its
  messages. A window only moves the limit; more scheduled tasks than it
  holds bring the problem back, and the load is spread less evenly over
  several workers.
- **Use Celery's [native delayed
  delivery](https://docs.celeryq.dev/en/stable/userguide/routing.html#native-delayed-delivery)**
  (RabbitMQ only, from Celery 5.5). The message goes to delay queues and
  reaches the work queue only when due, so no worker holds it. It needs a
  quorum queue on a **topic** exchange: with the default queue (classic, on
  a direct exchange), Celery logs "Direct exchanges are not supported with
  native delayed delivery" and falls back to held tasks. Declare the queue
  in your worker entry point, for example:

  ```python
  from kombu import Exchange, Queue

  celery_app.conf.task_queues = [
      Queue(
          "my_app",
          Exchange("my_app", type="topic"),
          routing_key="my_app",
          queue_arguments={"x-queue-type": "quorum"},
      )
  ]
  celery_app.conf.task_default_queue = "my_app"
  celery_app.conf.task_default_exchange = "my_app"
  celery_app.conf.task_default_routing_key = "my_app"
  ```

  Every app that publishes these tasks (for example, the web app) needs the same
  queue settings as the worker, so that it publishes to the queue the
  worker consumes. A classic queue can't be redeclared as a quorum queue, so use a new
  queue name, and let workers also consume the old queue for a release so
  that queued tasks still run. Native delayed delivery declares 28
  additional queues, which costs broker memory and disk; it needs RabbitMQ
  3.10 or later with quorum queues allowed (check this for an external
  broker), and does not work with Redis or SQS, where scheduled tasks stay
  with the worker.

::: foca.models.config.JobsConfig
    options:
      members: false
