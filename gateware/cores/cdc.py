"""Timing-constraint tags for Gray-coded clock-domain crossings.

The Gray-coded FIFO pointers and the clock supervisor's rate counter cross
clock domains one bit at a time. LiteX's global false path covers the first
stage of every MultiReg, which ignores the absolute delay but leaves the skew
between the bits of a Gray bus unconstrained. The SoC target emits set_bus_skew
constraints for the crossings tagged here; set_bus_skew constrains the signals
of a bus rather than a single path, so the asynchronous clock groups and the
MultiReg false path do not override it.
"""

# Clock roles the target knows the periods of. Stream instances use names like
# "stream_rx0"; cdc_role maps those to the shared "stream" role.
CDC_ROLES = ("sys", "stream", "rfic")


def cdc_role(domain):
    """Maps a clock domain name to the role used in the XDC constraints."""
    if domain in CDC_ROLES:
        return domain
    for role in CDC_ROLES:
        if domain.startswith(role):
            return role
    return None


def tag_gray_source(signal, src_role, dst_role):
    """Tags a Gray-coded source register for one set_bus_skew constraint."""
    if src_role is None or dst_role is None or src_role == dst_role:
        return
    if src_role not in CDC_ROLES or dst_role not in CDC_ROLES:
        raise ValueError(f"unknown CDC clock roles {src_role} -> {dst_role}")
    signal.attr.add((f"cdc_gray_{src_role}_to_{dst_role}", "true"))
