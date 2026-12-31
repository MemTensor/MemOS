"""Storage-layer errors. The API layer maps each to an error code."""

from memos.exceptions import MemOSError


class ProjectDBError(MemOSError): ...


class PoolCapacityError(ProjectDBError, TimeoutError):
    """Every pool slot remained checked out for the caller's capacity budget."""


class SpaceNotFoundError(ProjectDBError):
    """Space does not exist or does not belong to the given project."""


class TopicNotFoundError(ProjectDBError):
    """Topic does not exist or does not belong to the given project."""


class EntryNotFoundError(ProjectDBError):
    """Entry does not exist or does not belong to the given project."""


class UpdateConflictError(ProjectDBError):
    """update_time supplied by the caller differs from the stored value."""


class SpaceClearedError(ProjectDBError):
    """The space was cleared after the task was accepted; the change set is discarded."""


class VersionConflictError(ProjectDBError):
    """A topic version differs from expected_version; the change set is rolled back."""


class AmbiguousConversationError(ProjectDBError):
    """Without a project restriction, the conversation key is visible under more than one
    project; the caller must narrow the scope."""


class QueryAbortedError(ProjectDBError):
    """A statement inside BaseProjectDB.savepoint failed (timeout, or bad input such as a
    vector of the wrong dimension); the savepoint was rolled back and the transaction stays
    usable."""


class LeaseLostError(ProjectDBError):
    """The job is no longer in the claimed stage under this lease_token: its lease expired
    and another worker claimed it, it advanced or failed already, or it was deleted with its
    Episode; nothing was written."""
