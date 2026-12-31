class EvolutionError(Exception):
    """Base class for evolution failures."""


class EvolutionNotFound(EvolutionError):
    pass


class EvolutionConflict(EvolutionError):
    pass
