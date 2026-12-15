"""Read WeChat article evidence on demand."""

from ..access.control import is_allowed


async def read_wechat_article(services, event, url):
    return await services.discussion.read_article(event, url, "wechat", is_allowed)
