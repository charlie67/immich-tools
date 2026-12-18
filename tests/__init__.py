# Runs before any test module imports autostack: never let tests touch the real ./data folder.
import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="autostack-test-")
os.environ["IMMICH_URL"] = "http://127.0.0.1:9"
os.environ["IMMICH_API_KEY"] = "test"
