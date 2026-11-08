import sys

from .cli import main

# Propagate the exit code: `main()` returns non-zero for a failure a script needs to see (a port
# already in use, say). Calling main() bare made every failure look like success to the shell.
sys.exit(main())
