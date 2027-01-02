"""The runner of the agents: AGENTS-CRYPTO.md, sections 8 to 10, and README.md here."""
import sys
from pathlib import Path

# agent_format.py and shopping.py, which are shared with the app. Beside runner/ in the repository
# and where install.sh puts it.
sys.path.append(str(Path(__file__).resolve().parent.parent / "python"))
