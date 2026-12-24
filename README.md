# Human Spider

Crawl the web looking for human-authored blogs.

My blog post when I started this: [Human.json](https://nedbatchelder.com/blog/202603/humanjson).

This started from [Beto Dealmeida's human.json](https://codeberg.org/robida/human.json) idea, but has grown.

Aggregators of blogs:

- [The IndieWeb](https://indieblog.page/)
- [the no ai webring](https://baccyflap.com/noai/)
- [Ye Olde Blogroll](https://blogroll.org/)
- [A Website Is A Room](https://a-website-is-a-room.net/)
- [ooh.directory](https://ooh.directory/)
- [Bubbles](https://bubbles.town)
- [MelonLand Surf Club](https://melonland.net/surf-club)
- [Hotline webring](https://hotlinewebring.club/)
- [geekring.net](https://geekring.net/)
- Sites with a human.json file in a GitHub repo

I also try to track or follow other kinds of metadata on pages or sites:

- [wander.js](https://codeberg.org/susam/wander#readme)
- [meta tags](https://developer.mozilla.org/en-US/docs/Web/HTML/Reference/Elements/meta) like `author` and `fediverse:creator`.
- [link rel attributes](https://developer.mozilla.org/en-US/docs/Web/HTML/Reference/Attributes/rel) for RSS feeds, blogrolls, and `rel=me`.
- [Mastodon](https://docs.joinmastodon.org/methods/accounts/) accounts named by `fediverse:creator`, `rel=me`, or webfinger. I crawl the websites in the profiles of their followers and follows.
- [JSON-LD](https://json-ld.org/)
- [webmention](https://webmention.io/)
- [webfinger](https://swicg.github.io/activitypub-webfinger/)
- [llms.txt](https://llmstxt.org/)

## Running

A crawl needs a configuration file:

    uv run spider.py default.toml > out.txt

[default.toml](default.toml) has all of the settings and their default values. It's always read first, so your own file only needs the settings you want to change. `make spider` uses default.toml, or you can choose another file with `make spider CONFIG=quick.toml`.

To find sites through GitHub, run `make github` before a crawl. It searches for repos with a human.json file and writes the addresses of their sites to github_sites.txt. The crawl then looks for the live human.json on each site. It needs a GitHub token in the `GITHUB_TOKEN` environment variable. The token doesn't need any scopes.

## To do

Other sources to explore:

- https://docs.octothorp.es/
- https://theindex.fyi
- https://www.brisray.com/web/webring-list.htm

Other linking standards:

- FOAF: https://xmlns.com/foaf/spec/
- XBEL: https://pyxml.sourceforge.net/topics/xbel/
