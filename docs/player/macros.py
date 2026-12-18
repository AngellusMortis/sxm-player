"""Jinja macros for the docs pages, loaded by zensical.extensions.macros."""


def define_env(env):
    """Expose variables and macros to docs pages."""

    @env.macro
    def stream_url(channel, host="127.0.0.1", port=9999):
        """Return the HLS playlist URL for a channel id, name, number, or GUID."""
        return f"http://{host}:{port}/{channel}.m3u8"
