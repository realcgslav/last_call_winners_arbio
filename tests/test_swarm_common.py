"""The swarm harness runs the operator's guest-token command without a shell."""

import shlex
import sys

import pytest

from swarm.common import Endpoint


def endpoint(cmd: str) -> Endpoint:
    return Endpoint(guest_token_cmd=cmd)


def test_token_command_gets_the_booking_as_one_argument():
    cmd = f"{shlex.quote(sys.executable)} -c 'import sys; print(\"tok-\" + sys.argv[1])' {{booking}}"
    booking = "rsv-3eeb36b503f1"
    assert endpoint(cmd).guest_params(booking) == {"token": "tok-" + booking}


@pytest.mark.parametrize("booking", ["rsv-1; touch pwned", "$(id)", "a b", "x" * 65])
def test_token_command_refuses_anything_but_a_booking_id(booking):
    with pytest.raises(ValueError):
        endpoint("echo {booking}").guest_params(booking)
