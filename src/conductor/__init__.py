"""Conductor: a durable runtime for LLM agents.

The process can die mid-run. The run is the event log in Postgres, not the
memory of this process. Resume folds the log and continues from the last
committed step.
"""

__version__ = "0.1.0"
