class DAQReadTimeout(TimeoutError):
    """The requested samples were not acquired within the read timeout."""


def checkReadIntoBuffer(out, nChans):
    """Raise ValueError unless *out* can take a readInto() of a task with *nChans* channels.

    Parameters
    ----------
    out : ndarray
        Must be a writeable, C-contiguous (samples, nChans) array.
    nChans : int
        The number of channels in the task.
    """
    if out.ndim != 2 or not out.flags.c_contiguous or not out.flags.writeable:
        raise ValueError("readInto() needs a writeable, C-contiguous (samples, nChans) array")
    if out.shape[1] != nChans:
        raise ValueError(f"readInto() array has {out.shape[1]} columns; task has {nChans} channels")
