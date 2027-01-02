Answers of the MCP proxy's `fetch_search`, for test_runner.py.

- `kijiji.json`: in the shape that the proxy's own parser gives of a Kijiji page. Every ad is invented: title, price and number.
  The cars are what such a page mixes in. The last two are in the shape of ads that a first version got wrong.
- `facebook.json`: the same for a Facebook Marketplace page. Every listing is invented.
- `shopping.json`: a shop's answer in the same shape, invented: no real one was saved.
- `briefs.json`: four briefs, each with a model's plan of it and some listings with what a model says of each. All of it is
  written by hand, answers included: the tests show what the runner does with such answers, not how well a model gives them.
- `shopping_3090.json`: in the shape of the real answer of Google Shopping to "RTX 3090" (gl=ca) of 2026-12-30, as the owner reported it: 40
  offers, 14 of them of the seller "Amazon CA", all with a price, one of "$3,129.99". The other sellers, the titles, the links and the
  other prices are invented: the answer itself was not saved.
- `shopping_gpu16.json`: the real answer of serper.dev to "GPU 16GB" (gl=ca), asked by the runner's own code on 2026-12-30, as it came: 40 offers of 13
  sellers, three of them with the seller and title of another one.
- `bankofcanada.json`: the Bank of Canada's answer of 2026-12-30 to the address in `runner/rate.py`, as it came.
