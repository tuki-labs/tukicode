import pytest


@pytest.fixture(autouse=True)
def clean_tool_state():
    """Files read, processes and the stop signal are shared by the whole program."""
    from tools import shell_tools
    from tools.undo import history
    from tools.workspace import ledger
    ledger.clear()
    history.clear()
    shell_tools.clear_stop()
    yield
    shell_tools.stop_all()
    shell_tools.set_display(None)
