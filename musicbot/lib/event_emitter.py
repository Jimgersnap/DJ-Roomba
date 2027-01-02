import asyncio
import collections
import inspect
import logging
from typing import Any, Callable, DefaultDict, List, Set

log = logging.getLogger(__name__)

EventCallback = Callable[..., Any]
EventList = List[EventCallback]
EventDict = DefaultDict[str, EventList]


class EventEmitter:
    def __init__(self) -> None:
        """
        Manage a collection of events and an event loop to run callbacks
        that are also co-routines.
        """
        self._events: EventDict = collections.defaultdict(list)
        self.loop: asyncio.AbstractEventLoop = asyncio.get_event_loop()
        self._task_pool: Set[asyncio.Task[Any]] = set()

    def emit(self, event: str, *args: Any, **kwargs: Any) -> None:
        """
        Trigger all callbacks registered with `event` to be fired using
        the arguments passed to this function.
        """
        if event not in self._events:
            return

        for cb in list(self._events[event]):
            try:
                if inspect.iscoroutinefunction(cb):
                    # Create the task and save a reference to ensure it is not
                    # garbage collected early.
                    t = self.loop.create_task(
                        cb(*args, **kwargs),
                        name=f"MB_EE_{type(self).__name__}_{cb.__name__}",
                    )
                    self._task_pool.add(t)
                    t.add_done_callback(self._end_task)
                else:
                    cb(*args, **kwargs)

            except Exception:  # pylint: disable=broad-exception-caught
                log.exception("Exception in the handler of event:  %s", event)

    def _end_task(self, task: asyncio.Task[Any]) -> None:
        """Forget a finished task, and log the exception that ended it."""
        self._task_pool.discard(task)
        if not task.cancelled() and task.exception():
            log.error(
                "Unhandled exception for task:  %s",
                task.get_name(),
                exc_info=task.exception(),
            )

    def on(self, event: str, callback: EventCallback) -> Any:
        """
        Schedule a `callback` to run each time `event` is emitted.
        """
        self._events[event].append(callback)
        return self
