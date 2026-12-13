"""AI Memory System: a layered memory for AI assistants.

SQL is the source of truth, vectors are for recall, Markdown files are for
instructions. Every nightly job is change-only and every write passes through
the redaction scanner first. Standard library only (Python 3.11+).
"""

__version__ = "0.1.0"
