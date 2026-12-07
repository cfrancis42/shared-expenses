const syntheticProfiles = [
    { id: 'a', full_name: 'Synthetic A', role: 'admin' },
    { id: 'b', full_name: 'Synthetic B', role: 'member' }
];
const syntheticPurchases = [{
    id: 'purchase', purchase_date: '2026-01-01', description: 'Synthetic purchase',
    amount: 20, paid_by: 'a', entered_by: 'a', receipt_path: 'synthetic/image.png'
}];
const syntheticPayments = [{
    payment_id: 'payment', event_version: '1', payment_date: '2026-01-02',
    entered_by: 'a', payer: 'b', recipient: 'a', cents: '200', original_cents: '200',
    action: 'record'
}];
let balance = { active: true, enabled: true, balance: '800', revision: '1', first_id: 'a', second_id: 'b' };
const requests = [];
const receiptCalls = [];
let loseResponse = true;

const db = {
    auth: {
        getSession: async () => ({ data: { session: null } }),
        signInWithPassword: async () => ({ data: { user: { id: 'a' } } }),
        signOut: async () => ({})
    },
    from(table) {
        let data = { profiles: syntheticProfiles, purchases: syntheticPurchases, categories: [] }[table]
            .map(row => ({ ...row }));
        const query = {
            select: () => query, order: () => query, range: () => query,
            eq: (key, value) => { data = data.filter(row => row[key] === value); return query; },
            gte: (key, value) => { data = data.filter(row => row[key] >= value); return query; },
            lte: (key, value) => { data = data.filter(row => row[key] <= value); return query; },
            insert: row => {
                data = [{ ...row, id: 'new-purchase' }];
                syntheticPurchases.push(data[0]);
                return query;
            },
            update: row => {
                Object.assign(syntheticPurchases[0], row);
                return query;
            },
            single: async () => ({ data: data[0] }),
            then: resolve => Promise.resolve({ data }).then(resolve)
        };
        return query;
    },
    storage: {
        from: bucket => ({
            createSignedUrl: async (path, time) => {
                receiptCalls.push([bucket, path, time]);
                return { data: { signedUrl: 'data:image/gif;base64,R0lGODlhAQABAAAAACw=' } };
            },
            upload: async (path, file, options) => {
                receiptCalls.push([bucket, path, file.type, options.upsert]);
                return {};
            },
            remove: async paths => {
                receiptCalls.push([bucket, ...paths]);
                return {};
            }
        })
    },
    async rpc(name, args) {
        if (name === 'v11_balance') return { data: balance };
        if (name === 'v11_payment_history') return { data: syntheticPayments.filter(row =>
            (!args.date_start || row.payment_date >= args.date_start) &&
            (!args.date_end || row.payment_date <= args.date_end)) };
        requests.push(args);
        if (loseResponse) {
            loseResponse = false;
            balance = { ...balance, balance: '0', revision: '2' };
            return { error: { message: 'Synthetic connection failure' } };
        }
        return { data: balance };
    }
};

async function runUiChecks() {
    let checks = 0;
    const check = (condition, label) => {
        if (!condition) throw new Error(label);
        checks++;
    };
    const tick = () => new Promise(resolve => setTimeout(resolve, 0));
    const navigate = id => document.querySelector(`[data-page="${id}"]`).click();
    $('login-form').dispatchEvent(new Event('submit', { cancelable: true }));
    await tick();
    check(!$('app-screen').hidden, 'sign-in and bootstrap');

    navigate('summary-page');
    await tick();
    check($('total-expenses').textContent === '$20.00', 'all-date purchase spending');
    $('summary-start').value = '2026-02-01';
    $('calculate-summary').click();
    await tick();
    check($('total-expenses').textContent === '$0.00' &&
        $('settlement-result').textContent.includes('$8.00'), 'independent continuous balance');

    $('summary-end').value = '2025-01-01';
    $('calculate-summary').click();
    await tick();
    check($('settlement-result').textContent.includes('$8.00') &&
        !$('record-payment').disabled, 'invalid spending range leaves balance available');
    $('record-payment').click();
    await tick();
    check($('payment-dialog').open && $('payment-amount').value === '8.00', 'prefilled payment');
    $('payment-amount').value = '8.01';
    $('save-payment').click();
    check(requests.length === 0 && $('payment-message').textContent.includes('payable'), 'UI cap');
    $('payment-amount').value = '8.00';
    $('save-payment').click();
    await tick();
    check($('save-payment').textContent.includes('Retry') && $('payment-amount').disabled, 'retry stays immutable');
    check(!!sessionStorage.getItem(paymentStorageKey()), 'retry saved in tab session');
    $('payment-dialog').close();
    pendingPayment = restorePendingPayment();
    $('record-payment').click();
    $('save-payment').click();
    await tick();
    check(JSON.stringify(requests[0]) === JSON.stringify(requests[1]), 'identical request retry');
    check(!$('payment-dialog').open && $('record-payment').disabled, 'zero balance disables recording');

    navigate('history-page');
    await tick();
    check($('purchase-list').firstElementChild.classList.contains('payment-card') &&
        $('history-message').textContent.includes('$20.00'), 'payment sorting and exclusion from spending');
    $('history-start').value = '2026-01-02';
    $('filter-history').click();
    await tick();
    check($('purchase-list').children.length === 1 &&
        $('history-message').textContent.includes('$0.00'), 'payment-only filter');
    $('clear-history').click();
    await tick();
    const buttons = [...$('purchase-list').querySelectorAll('button')];
    buttons.find(button => button.textContent === 'View Receipt').click();
    await tick();
    check(!!document.querySelector('.receipt-image') && receiptCalls[0][2] === 300, 'signed receipt access');
    buttons.find(button => button.textContent === 'Edit').click();
    check($('description').value === 'Synthetic purchase', 'purchase edit navigation');
    $('description').value = 'Synthetic purchase edited';
    let transfer = new DataTransfer();
    transfer.items.add(new File(['synthetic bytes'], 'synthetic.png', { type: 'image/png' }));
    $('receipt').files = transfer.files;
    $('purchase-form').dispatchEvent(new Event('submit', { cancelable: true }));
    await tick();
    check(syntheticPurchases[0].description === 'Synthetic purchase edited' &&
        receiptCalls[1][2] === 'image/png' && receiptCalls[2][1] === 'synthetic/image.png',
        'purchase edit and receipt replacement');
    $('description').value = 'New synthetic purchase';
    $('amount').value = '5.00';
    $('purchase-form').dispatchEvent(new Event('submit', { cancelable: true }));
    await tick();
    check(syntheticPurchases.length === 2, 'new purchase entry');
    document.body.dataset.tests = `passed-${checks}`;
}

addEventListener('DOMContentLoaded', () => runUiChecks().catch(error => {
    document.body.dataset.tests = `failed: ${error.message}`;
}));
