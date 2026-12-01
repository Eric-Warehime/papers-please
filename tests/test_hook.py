from papers_please import hook


def test_declined_suppressions_are_not_raised_again():
    diff = "+++ b/a.py\n+x = 1  # noqa\n-def test_a():\n"
    st = {}
    assert "added: x = 1  # noqa" in hook._suppressions(diff, st)
    st["declined"] = st.pop("raised")
    assert hook._suppressions(diff, st) == ""
    assert "added: y = 2  # noqa" in hook._suppressions(diff + "+y = 2  # noqa\n", st)
