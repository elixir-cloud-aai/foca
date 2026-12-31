# `custom`

App-specific settings can be kept in the same configuration file, in section
`custom`, and validated against a [pydantic](https://docs.pydantic.dev/)
model:

```yaml title="config.yaml"
custom:
  environment: production
  storage:
    url: https://storage.example.org
    max_size: 1000000
```

```python title="my_app/config.py"
from pydantic import BaseModel


class StorageConfig(BaseModel):
    url: str
    max_size: int = 100_000


class CustomConfig(BaseModel):
    environment: str = "development"
    storage: StorageConfig
```

```python title="my_app/app.py"
from foca import Foca

app = Foca(
    config_file="config.yaml",
    custom_config_model="my_app.config.CustomConfig",
).create_app()
```

The section is validated when the app is created; FOCA raises a `ValueError`
if it does not match the model. Afterwards, `get_config().custom` is an
instance of the model:

```python
from foca import get_config

max_size = get_config().custom.storage.max_size
```

FOCA keeps the section as an untyped extra field of its configuration, so
type checkers do not know the model. Use `get_custom_config()` to get it
typed, for example, in a helper of your app:

```python title="my_app/config.py"
from foca import get_custom_config


def get_storage_config() -> StorageConfig:
    return get_custom_config(CustomConfig).storage
```

`get_custom_config()` raises a `RuntimeError` if the custom configuration is
not an instance of the model. This is the case if `custom_config_model` is
not set (the section is then a dictionary, if present), or if it is set to
another module path than the one your code imports the model from (here,
`my_app.config.CustomConfig`): a model imported under another module path
is another class.

Without `custom_config_model`, the section (like any other unknown top-level
section) is passed through as is, as a dictionary.

Do not put secrets into configuration files; [reference environment
variables](#secrets) instead, or read them directly (for example, with
[pydantic-settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)).

## Secrets

Use [`SecretStr`](https://docs.pydantic.dev/latest/api/types/#pydantic.types.SecretStr)
for fields with secrets, so that they don't show up in `repr()`, logs or tracebacks, and
take their values [from the environment](index.md#references-to-environment-variables):

```yaml title="config.yaml"
custom:
  storage:
    secret_key: ${STORAGE_SECRET_KEY}
```

```python title="my_app/config.py"
from pydantic import BaseModel, SecretStr


class StorageConfig(BaseModel):
    secret_key: SecretStr
```

Read them with `.get_secret_value()`.
