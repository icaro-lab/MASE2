"""Run the invitation-channel example without a provider."""

from package import make_request

from mase.recipes import run_example

if __name__ == "__main__":
    raise SystemExit(run_example(make_request, __doc__))
