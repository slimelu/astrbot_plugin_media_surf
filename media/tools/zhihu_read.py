"""Read Zhihu evidence on demand."""

from ..access.control import is_allowed


async def read_zhihu(services, event, url):
    return await services.discussion.read_article(event, url, "zhihu", is_allowed)
