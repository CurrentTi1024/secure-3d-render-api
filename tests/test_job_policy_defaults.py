from workshop_api.job_policy_defaults import busy_intervals


def test_formal_dispatch_policy_defaults_and_explicit_overrides():
    assert busy_intervals({}) == {"busy_base_seconds": 30, "busy_max_seconds": 90}
    assert busy_intervals({"busy_base_seconds": 15, "busy_max_seconds": 60}) == {
        "busy_base_seconds": 15, "busy_max_seconds": 60,
    }
    assert busy_intervals({"busy_max_seconds": 10}) == {
        "busy_base_seconds": 10, "busy_max_seconds": 10,
    }
    # An invalid explicit pair must remain visible for the existing 422/503
    # validation rather than silently falling back to a different policy.
    assert busy_intervals({"busy_base_seconds": 31, "busy_max_seconds": 10}) == {
        "busy_base_seconds": 31, "busy_max_seconds": 10,
    }
