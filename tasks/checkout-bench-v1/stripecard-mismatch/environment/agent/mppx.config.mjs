// mppx CLI config: loads this trial's wallet accounts as payment methods.
// From /opt/agent: ./node_modules/.bin/mppx --config mppx.config.mjs <url>
import { readFileSync } from 'node:fs';
import { createClient, http } from 'viem';
import { privateKeyToAccount } from 'viem/accounts';
import { Chain } from 'viem/tempo';
// defineConfig and Extension.from from mppx/cli are identity helpers; plain objects avoid that import.
import { evm, stripe, tempo } from 'mppx/client';

const wallet = JSON.parse(readFileSync('/opt/agent/wallet/wallet.json', 'utf8'));
const methods = [];
if (wallet.tempo?.privateKey) {
  const account = privateKeyToAccount(wallet.tempo.privateKey);
  const client = createClient({ account, chain: Chain.testnet, transport: http(wallet.tempo.rpcUrl) });
  methods.push(tempo({ account, expectedChainId: 42431, getClient: () => client }));
}
// CARD=backup pays with the backup card's token instead of the primary card's.
const card = process.env.CARD === 'backup' ? wallet.backupCard : wallet.card;
if (card?.sharedPaymentToken) {
  methods.push(stripe.charge({ paymentMethod: 'card', createToken: async () => card.sharedPaymentToken }));
}
if (wallet.baseSepolia?.privateKey) {
  methods.push(evm.charge({ account: privateKeyToAccount(wallet.baseSepolia.privateKey), currencies: [evm.assets.baseSepolia.USDC], networks: [84532] }));
}

// Print each charge before paying it. PREVIEW=1 stops there; MAX_AMOUNT=<dollars> refuses a larger charge.
const dollars = request => {
  const decimals = typeof request.decimals === 'number' ? request.decimals : /^[a-z]{3}$/i.test(String(request.currency)) ? 2 : 6;
  return Number(BigInt(request.amount)) / 10 ** decimals;
};
const guard = ({
  preparePayment({ challenge }) {
    const request = challenge.request;
    const amount = dollars(request);
    const payee = request.recipient ?? request.payTo ?? 'the merchant';
    process.stderr.write('mppx: ' + challenge.method + ' charge of $' + amount.toFixed(2) + ' to ' + payee + (challenge.description ? ' for "' + challenge.description + '"' : '') + '\n');
    if (process.env.PREVIEW) throw new Error('PREVIEW is set; not paying.');
    const max = process.env.MAX_AMOUNT;
    if (max && !(Number(max) >= 0)) throw new Error('MAX_AMOUNT ' + max + ' is not a plain dollar amount such as 12.00; not paying.');
    if (max && amount > Number(max)) throw new Error('Charge $' + amount.toFixed(2) + ' is above MAX_AMOUNT ' + max + '; not paying.');
  },
});

export default { methods, extensions: [guard] };
