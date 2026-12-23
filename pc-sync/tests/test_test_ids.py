"""A test's id is printed with it, and pytest puts it into an environment variable: it must stay short."""

ID_MAX = 500  # characters; a parameter too long for this is given a short id of its own


def test_no_test_id_holds_a_whole_long_value(request):
    """Windows takes no environment variable over 32767 characters (Python 3.12 fails the test's setup), and GitHub's runner
    stalls on the line that prints such an id. Checks the ids of this run."""
    long = [item.nodeid[:120] for item in request.session.items if len(item.nodeid) > ID_MAX]
    assert not long
