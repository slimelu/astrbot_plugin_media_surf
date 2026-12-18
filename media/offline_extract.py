"""Parse a previously fetched page in an isolated, network-free child."""
import json
import sys


def deny_io(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "subprocess.Popen", "os.system"}:
        raise OSError("offline parser")


def main():
    sys.addaudithook(deny_io)
    from yt_dlp import YoutubeDL, parse_options
    from yt_dlp.extractor.generic import GenericIE

    url, html = json.load(sys.stdin.buffer)
    opts = parse_options(sys.argv[1:]).ydl_opts
    with YoutubeDL(opts, auto_init=False) as ydl:
        def offline(*args, **kwargs):
            raise OSError("offline parser")
        ydl.urlopen = offline
        entries = list(GenericIE(ydl)._extract_embeds(url, html, info_dict={"title": "video", "age_limit": 0}))
        if len(entries) != 1 or entries[0].get("has_drm") or entries[0].get("_type") == "playlist":
            return ""
        for fmt in reversed(entries[0].get("formats") or entries):
            link = fmt.get("url") or ""
            if (link.startswith(("https://", "http://")) and not fmt.get("has_drm")
                    and fmt.get("vcodec") != "none" and (fmt.get("filesize") or 0) <= opts["max_filesize"]):
                return link
    return ""


if __name__ == "__main__":
    sys.stdout.write(json.dumps(main()) + "\n")
