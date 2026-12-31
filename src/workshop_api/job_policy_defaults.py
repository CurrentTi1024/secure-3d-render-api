"""Source-specific formal dispatch policy keys (not interactive retry policy)."""

def scoped_dispatch_keys(scope):
    """DB keys by worker scope, mapped to the established internal names."""
    if scope not in ("image_video", "text"):
        raise ValueError("Unknown generation scope.")
    return {
        "max_dispatch_retries": f"{scope}_max_dispatch_retries",
        "busy_base_seconds": f"{scope}_dispatch_retry_base_seconds",
        "busy_max_seconds": f"{scope}_dispatch_retry_max_seconds",
    }
