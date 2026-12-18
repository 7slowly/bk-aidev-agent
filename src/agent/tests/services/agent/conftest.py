import pytest
from aidev_agent.core.tools.memory import clear_memory_cooldowns


@pytest.fixture(autouse=True)
def isolated_memory_cooldown_cache():
    clear_memory_cooldowns()
    yield
    clear_memory_cooldowns()
