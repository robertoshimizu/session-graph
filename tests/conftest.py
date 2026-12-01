"""Keep the developer's .env from enabling Langfuse during tests."""

import os

# Pipeline modules call load_dotenv() on import. It never overrides variables
# that already exist, so blank keys here keep the real Langfuse credentials out
# of the test process. Tests that exercise tracing set their own fake keys.
for name in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
    os.environ[name] = ""
