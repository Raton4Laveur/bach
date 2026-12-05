"""Offline test doubles. Agents: use these instead of live OpenAlex."""

from lit_search.testing.openalex_patch import openalex_mock

__all__ = ["openalex_mock"]
