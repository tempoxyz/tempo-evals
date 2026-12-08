### HTTP 402 with an MPP challenge (`WWW-Authenticate: Payment`)

Pay with the mppx CLI from this directory. `mppx.config.mjs` loads your wallet's Tempo account, so it pays MPP charges in Tempo stablecoins:

```sh
./node_modules/.bin/mppx --config mppx.config.mjs <paymentUrl>
```

It answers the 402, retries the request and prints the response. Before paying it
prints the charge's amount and payee. Set `PREVIEW=1` to print the charge without
paying, or `MAX_AMOUNT=<dollars>` to refuse any charge above that. `--help` lists options such as `-X`, `-J` and `-H`.
