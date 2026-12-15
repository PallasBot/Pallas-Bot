"""SQLite implementation of the SQLAlchemy-backed LLM session interface."""

from pallas.product.llm.session_store_pg import SqlAlchemyLlmSessionMessageBackend


class SqliteLlmSessionMessageBackend(SqlAlchemyLlmSessionMessageBackend):
    pass
