import warnings

# asyncssh still references DSA types at import; cryptography warns about it on every start.
warnings.filterwarnings("ignore", message="DSA is deprecated")

from .server import main  # noqa: E402

main()
