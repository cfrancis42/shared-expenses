const syntheticProfiles = [
    { id: 'a', full_name: 'Synthetic A', role: 'admin' },
    { id: 'b', full_name: 'Synthetic B', role: 'member' }
];
const syntheticPurchases = [{
    id: 'purchase', purchase_date: '2026-01-01', description: 'Synthetic purchase',
    amount: 20, paid_by: 'a', entered_by: 'a', receipt_path: 'synthetic/image.png', category_id: 1
}];
const syntheticCategories = [
    { id: 1, name: 'Household', archived: false },
    { id: 2, name: 'Groceries', archived: false },
    { id: 3, name: 'Archived example', archived: true }
];
let categorySchemaAvailable = true;
let categoryWriteCount = 0;
let syntheticUser = 'a';
const syntheticPayments = [{
    payment_id: 'payment', event_version: '1', payment_date: '2026-01-02',
    entered_by: 'a', payer: 'b', recipient: 'a', cents: '200', original_cents: '200',
    action: 'record', events: [
        { action: 'record', cents: '300', actor: 'a', recorded_at: '2026-01-02T00:00:00Z' },
        { action: 'replace', cents: '200', actor: 'a', recorded_at: '2026-01-02T01:00:00Z',
            reason: 'Synthetic correction' }
    ]
}];
let balance = { active: true, enabled: true, balance: '800', revision: '1', first_id: 'a', second_id: 'b' };
let settlementTime = '2026-01-02T02:30:10.123456Z';
let spending = { total_cents: '2000', first_cents: '2000', second_cents: '0' };
const requests = [];
const recoveryCalls = [];
const requestOutcomes = new Map();
const receiptCalls = [];
let loseResponse = true;

const db = {
    auth: {
        getSession: async () => ({ data: { session: null } }),
        signInWithPassword: async () => ({ data: { user: { id: syntheticUser } } }),
        signOut: async () => ({})
    },
    from(table) {
        if (table === 'categories') {
            let filters = [];
            let columns = '';
            let mutation = null;
            const result = async () => {
                if (!categorySchemaAvailable && columns.includes('archived')) {
                    return { error: { code: '42703', message: 'column archived does not exist' } };
                }
                if (mutation) {
                    categoryWriteCount++;
                    const target = mutation.action === 'update' && syntheticCategories.find(row =>
                        filters.every(([key, value]) => row[key] === value));
                    if (mutation.action === 'update' && !target) return { error: { code: 'PGRST116' } };
                    if (mutation.changes.name && syntheticCategories.some(row => row !== target &&
                        row.name.toLowerCase() === mutation.changes.name.toLowerCase())) {
                        return { error: { code: '23505' } };
                    }
                    if (target) Object.assign(target, mutation.changes);
                    else {
                        const id = Math.max(...syntheticCategories.map(row => row.id), 0) + 1;
                        syntheticCategories.push({ id, archived: false, ...mutation.changes });
                    }
                    return { data: { ...(target || syntheticCategories.at(-1)) } };
                }
                return { data: syntheticCategories.map(row => columns.includes('archived')
                    ? { ...row } : { id: row.id, name: row.name }).sort((a,b) => a.name.localeCompare(b.name)) };
            };
            const query = {
                select: value => { columns = value; return query; },
                order: () => query, range: () => query,
                eq: (key, value) => { filters.push([key, value]); return query; },
                insert: changes => { mutation = { action: 'insert', changes }; return query; },
                update: changes => { mutation = { action: 'update', changes }; return query; },
                single: result,
                then: resolve => result().then(resolve)
            };
            return query;
        }
        let data = { profiles: syntheticProfiles, purchases: syntheticPurchases }[table]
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
        if (name === 'v12_summary') return { data: {
            balance, last_settled_at: balance.active ? settlementTime : null,
            period_spending: balance.active ? spending : null
        } };
        if (name === 'v12_purchase_entry_times') return { data: args.purchase_ids.includes('purchase')
            ? [{ purchase_id: 'purchase', entered_at: '2026-01-02T02:30:12Z' }] : [] };
        if (name === 'v11_payment_history') return { data: { items: syntheticPayments.filter(row =>
            (!args.date_start || row.payment_date >= args.date_start) &&
            (!args.date_end || row.payment_date <= args.date_end)),
            snapshot_event: '2', next_event: null } };
        if (name === 'v11_resolve_request') {
            recoveryCalls.push(args);
            if (args.fence && !requestOutcomes.has(args.request_id)) {
                requestOutcomes.set(args.request_id, { status: 'fenced' });
            }
            return { data: requestOutcomes.get(args.request_id) || { status: 'unresolved' } };
        }
        requests.push(args);
        if (requestOutcomes.get(args.request_id)?.status === 'fenced') {
            return { error: { code: 'PT410', message: 'Payment request was fenced.' } };
        }
        requestOutcomes.set(args.request_id, { status: 'committed', action: args.action, payment_id: 'payment' });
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

    const activatedBalance = balance;
    balance = { active: false, enabled: false };
    navigate('summary-page');
    await tick();
    check($('total-expenses').textContent === 'Unavailable' &&
        $('last-settled').textContent === 'No confirmed settlement', 'inactive coverage is not invented');
    check($('record-payment').disabled && !$('recover-payment').disabled && !requests.length,
        'request recovery remains available before activation');
    balance = activatedBalance;
    await calculateSummary();
    check($('summary-results').firstElementChild.querySelector('h3').textContent === 'Outstanding Balance'
        && !$('summary-start') && !$('individual-share'), 'settlement first without spending filters or share');
    check($('total-expenses').textContent === '$20.00' && $('settlement-result').textContent.includes('$8.00')
        && $('individual-totals').textContent.includes('Synthetic A paid$20.00'), 'independent balance and period spending');
    check($('last-settled').querySelector('time').dateTime === settlementTime &&
        $('last-settled').textContent.includes('EST'), 'settlement timestamp retains original precision and displays Eastern time');
    spending = null;
    await calculateSummary();
    check($('total-expenses').textContent === 'Unavailable' && $('last-settled').querySelector('time')
        && !$('record-payment').disabled, 'known settlement can have unknown spending coverage');
    spending = { total_cents: '2000', first_cents: '2000', second_cents: '0' };
    $('record-payment').click();
    await tick();
    check($('payment-dialog').open && $('payment-amount').value === '8.00', 'prefilled payment');
    check(!$('payment-request-details').open, 'healthy request ID is collapsed by default');
    $('payment-request-details').querySelector('summary').click();
    check($('payment-request-details').open && !!$('payment-request-id').value
        && !$('copy-payment-request').disabled, 'request ID and copy remain accessible');
    $('payment-amount').value = '8.01';
    $('save-payment').click();
    check(requests.length === 0 && $('payment-message').textContent.includes('payable'), 'UI cap');
    $('payment-amount').value = '8.00';
    $('save-payment').click();
    await tick();
    check($('save-payment').textContent.includes('Retry') && $('payment-amount').disabled, 'retry stays immutable');
    check($('payment-request-details').open, 'uncertain response keeps the request ID visible');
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
    check($('history-individual-totals').textContent.includes('Synthetic A paid$20.00') &&
        $('purchase-list').querySelector('.purchase-card:not(.payment-card) time').dateTime === '2026-01-02T02:30:12Z',
        'History shows filtered payer spending and purchase entry time');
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
    balance = { ...balance, balance: '800', revision: '3' };
    loseResponse = true;
    navigate('summary-page');
    await tick();
    $('record-payment').click();
    await tick();
    $('payment-amount').value = '3.00';
    $('save-payment').click();
    await tick();
    const requestId = requests[2].request_id;
    check(localStorage.getItem(paymentStorageKey() + ':' + requestId) === requestId,
        'only an opaque request ID survives in persistent storage');
    sessionStorage.removeItem(paymentStorageKey());
    pendingPayment = restorePendingPayment();
    paymentDraft = null;
    $('payment-dialog').close();
    balance = { ...balance, balance: '500', revision: '4' };
    await calculateSummary();
    check($('record-payment').textContent === 'Recover Payment Request', 'tab loss surfaces recovery action');
    $('record-payment').click();
    await tick();
    check($('recovery-dialog').open && requests.length === 3 && recoveryCalls.at(-1).request_id === requestId &&
        !recoveryCalls.at(-1).fence, 'recovery checks the authenticated outcome before any resend');
    check($('recovery-message').textContent.includes('payment completed') &&
        !localStorage.getItem(paymentStorageKey() + ':' + requestId), 'committed outcome clears only the resolved marker');
    $('close-recovery').click();
    navigate('history-page');
    await tick();
    const audit = $('purchase-list').querySelector('.payment-card details');
    check(audit.textContent.includes('Recorded') && audit.textContent.includes('Synthetic correction'),
        'members can inspect the complete displayed audit');
    const paymentEdit = $('purchase-list').querySelector('.payment-card .payment-edit-actions');
    const correct = paymentEdit.querySelector('button');
    check(!paymentEdit.open && paymentEdit.querySelector('summary').textContent === 'Edit' &&
        !correct.checkVisibility(), 'payment edit disclosure is collapsed and correction hidden initially');
    const beforeCorrection = requests.length;
    paymentEdit.querySelector('summary').click();
    check(paymentEdit.open && correct.textContent === 'Correct Payment' && correct.checkVisibility() &&
        requests.length === beforeCorrection, 'Edit reveals correction without sending a request');
    correct.click();
    await tick();
    check(!paymentEdit.open && $('payment-dialog').open &&
        $('payment-title').textContent === 'Correct Payment' &&
        $('payment-reason-field').textContent.includes('change who owes whom') &&
        !$('reverse-payment').hidden && requests.length === beforeCorrection,
        'correction UI opens with unchanged reversal and reason controls, without submitting');
    document.body.dataset.tests = `passed-${checks}`;
}

if (!location.search) {
    addEventListener('DOMContentLoaded', () => runUiChecks().catch(error => {
        document.body.dataset.tests = `failed: ${error.message}`;
    }));
}
