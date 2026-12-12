"""Shared test setup."""
from unittest.mock import Mock

import aioresponses.core
from aiohttp import ClientResponse


class _CompatClientResponse(ClientResponse):
    """ClientResponse that accepts aioresponses' constructor arguments.

    aiohttp 3.14 added a required ``stream_writer`` argument to
    ClientResponse, which aioresponses 0.7.9 (the latest release) doesn't
    pass, so every mocked request fails with a TypeError. Supply a stand-in
    writer. Remove this once aioresponses supports aiohttp 3.14.
    """

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("stream_writer", Mock(output_size=0))
        super().__init__(*args, **kwargs)


aioresponses.core.ClientResponse = _CompatClientResponse
