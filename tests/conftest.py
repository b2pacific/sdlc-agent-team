"""Keep the tests away from the user's own hub data."""
import os
import tempfile

os.environ["HUB_DATA"] = tempfile.mkdtemp(prefix="hub-test-")
