# How it works

1. **Two loads.** Every URL is opened in a fresh Chromium context twice: with JavaScript disabled, then enabled. Both loads send the same honest user agent, follow redirects, and use a fresh profile. Every connection goes through the address guard, which refuses internal addresses at every redirect hop and for every subresource ([SECURITY.md](../SECURITY.md)). The second load waits for `load`, for the network to go idle (up to 5 s) and for the DOM to stay unchanged for the "quiet" time (default 1 s, at most 10 s).
2. **Extraction.** From each rendered DOM the checker reads the visible text (`innerText`, so hidden elements do not count and `<noscript>` text counts only when JavaScript is off), the title, meta tags, canonical link, JSON-LD blocks and link targets.
3. **Comparison** (`src/ssr_checker/comparison.py`, pure functions with unit tests).

| Part | Definition | Weight |
| --- | --- | --- |
| Content match | Share of the words visible with JavaScript that are also visible without it. Words are compared as a multiset: a word shown five times after rendering must appear five times in the server response to count fully. | 60% |
| Metadata match | For each of title, description, robots, canonical, og:title, og:description, og:image, twitter:title, twitter:description that is set in either version, the share that is identical in both. | 20% |
| Structured data match | Share of the JSON-LD blocks of the rendered page that the server response also contains (compared as parsed JSON). | 10% |
| Link match | Share of distinct link targets (fragments ignored) of the rendered page that the server response also contains. | 10% |

A part with nothing to compare counts as 100. A page whose rendered version has no visible words has a content match of 100 and gets a warning.

**Verdict** from the content match: 90% or more is *server-rendered*, 50% to 90% *partially server-rendered*, below 50% *client-rendered*. The score can be lower than the verdict suggests, for example when the body is server-rendered but JavaScript rewrites the metadata.

4. **Not scored.** HTTP 4xx and 5xx responses are reported as errors without a score. Hosts that cannot be reached, time out, or answer with something other than HTML are reported as failed with the reason.
5. **Screenshots.** Full-page PNGs (cropped at 4000 px) of both versions, and a diff: the rendered page faded, every pixel that differs from the server version painted red.

## Known blind spots

- Text that the server sends but CSS hides (`display: none`) does not count as visible, even though a crawler may read it.
- Content loaded after user interaction (tabs, "load more", infinite scroll) is not seen.
- Differences in text order, wording of equal length, or images are not detected, only the presence of words.
