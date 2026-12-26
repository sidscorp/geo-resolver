class NoMatch(RuntimeError):
    """No usable matching geometry, including an unresolved model turn."""

    code = "no_match"


class Ambiguous(RuntimeError):
    code = "ambiguous"

    def __init__(self, candidates):
        super().__init__("Select a source and ID")
        self.candidates = candidates
