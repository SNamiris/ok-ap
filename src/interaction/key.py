import time
from contextlib import ExitStack, contextmanager


class InputReleaseError(RuntimeError):
    """The original input device explicitly refused to release a held input."""


def release_held_input(interaction, key, *, mouse=False):
    """Cleanup also runs during cancellation. Only a definite refusal permits another up."""
    for _ in range(2):
        released = interaction.mouse_up(key=key) if mouse else interaction.send_key_up(key)
        if released is not False:
            return
    raise InputReleaseError(f"Could not release held input {key}")


@contextmanager
def hold_key(task, key):
    """Keep cleanup bound to the device that accepted the press, even after reconnect."""
    interaction = task.executor.interaction
    if task.send_key_down(key) is False:
        yield None
        return
    try:
        yield interaction
    finally:
        if task.executor.interaction is interaction:
            task.send_key_up(key)
        else:
            release_held_input(interaction, key)


def move_keys(self, keys, duration):
    """A partial chord must not leave any accepted direction held."""
    with ExitStack() as held:
        for key in keys:
            if held.enter_context(hold_key(self, key)) is None:
                return False
        time.sleep(duration)
    return True
