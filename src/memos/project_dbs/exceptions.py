"""Storage-layer errors. The API layer maps each to an error code."""

from memos.exceptions import MemOSError


class ProjectDBError(MemOSError): ...


class SpaceNotFoundError(ProjectDBError):
    """Space does not exist or does not belong to the given project."""


class DomainNotFoundError(ProjectDBError):
    """Domain is not registered in the space. `domain_id` names the first unknown id in
    request order when the lookup was by id (update_domains)."""

    def __init__(self, message: str, domain_id: str | None = None):
        super().__init__(message)
        self.domain_id = domain_id


class DomainAlreadyExistsError(ProjectDBError):
    """Renaming would collide with another domain in the same space."""


class DomainRenameConflictError(DomainAlreadyExistsError):
    """A rename in update_domains hit the unique domain name of the space: the reported item
    is the first one whose new name is the current name of another domain of the space or the
    new name of an earlier item of the batch. `old` is the domain's current name, `new` the
    requested one."""

    def __init__(self, message: str, old: str, new: str):
        super().__init__(message)
        self.old = old
        self.new = new


class DomainInUseError(ProjectDBError):
    """Domain is still referenced by a topic; the whole batch is rejected. `names` lists the
    referenced domains of the batch, earliest registered first, then by name."""

    def __init__(self, message: str, names: list[str] | None = None):
        super().__init__(message)
        self.names = list(names or [])


class DomainLimitExceededError(ProjectDBError):
    """Space would exceed the maximum number of domains."""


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
