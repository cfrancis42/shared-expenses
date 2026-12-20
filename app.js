/* ==========================================
   SHARED EXPENSES
   Version 1 - Application Logic
   ========================================== */

let currentUser = null;
let currentProfile = null;
let profiles = [];
let categories = [];
let editingPurchase = null;
let categoryManagementAvailable = false;
let categoryRequest = 0;
let categoryChoice = '';
const ADD_CATEGORY = '__add_category__';

const $ = id => document.getElementById(id);

const money = amount =>
    Number(amount).toLocaleString('en-US', {
        style: 'currency',
        currency: 'USD'
    });

function localDate(date = new Date()) {
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, '0');
    const day = String(date.getDate()).padStart(2, '0');

    return `${year}-${month}-${day}`;
}

function formatDate(date) {
    return new Date(date + 'T12:00:00')
        .toLocaleDateString('en-US', {
            month: 'short',
            day: 'numeric',

            year: 'numeric'
        });
}

const householdTime = new Intl.DateTimeFormat('en-US', {
    timeZone: 'America/New_York',
    year: 'numeric', month: 'short', day: 'numeric',
    hour: 'numeric', minute: '2-digit', second: '2-digit', timeZoneName: 'short'
});

function timestamp(value, unknown) {
    if (!value) return document.createTextNode(unknown);
    const time = element('time', householdTime.format(new Date(value)));
    time.dateTime = value;
    return time;
}

function message(id, text = '', type = '') {
    $(id).textContent = text;
    $(id).className = type;
}

function element(tag, text, className) {
    const node = document.createElement(tag);

    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;

    return node;
}

function personName(id) {
    return profiles.find(p => p.id === id)?.full_name
        || 'Unknown';
}

function categoryName(id) {
    return categories.find(c => c.id === id)?.name
        || 'Uncategorized';
}

/* ==========================================
   LOGIN AND AUTHENTICATION
   ========================================== */

$('login-form').addEventListener('submit', async event => {
    event.preventDefault();

    const button = event.target.querySelector('button');
    button.disabled = true;

    message('login-message', 'Signing in...');

    try {
        const { data, error } =
            await db.auth.signInWithPassword({
                email: $('email').value.trim(),
                password: $('password').value
            });

        if (error) throw error;

        $('password').value = '';

        await initializeApp(data.user);

    } catch (error) {
        await db.auth.signOut();
        message('login-message', error.message, 'error');
    } finally {
        button.disabled = false;
    }
});

async function initializeApp(user) {
    currentUser = user;

    const { data: profile, error } = await db
        .from('profiles')
        .select('*')
        .eq('id', user.id)
        .single();

    if (error || !profile) {
        throw new Error(
            'Your account has not been authorized.'
        );
    }

    currentProfile = profile;
    pendingPayment = restorePendingPayment();

    await loadReferenceData();

    $('welcome-message').textContent =
        `Welcome, ${profile.full_name}`;

    $('purchase-date').value = localDate();

    $('login-screen').hidden = true;
    $('app-screen').hidden = false;

    message('login-message');

    showPage('add-page');
}

$('logout-button').addEventListener('click', async () => {
    const { error } = await db.auth.signOut();

    if (error) {
        alert(error.message);
        return;
    }

    window.location.reload();
});

/* ==========================================
   LOAD PROFILES AND CATEGORIES
   ========================================== */

async function loadReferenceData() {
    const [profileResult, categoryResult] =
        await Promise.all([
            db.from('profiles')
                .select('*')
                .order('full_name'),

            readCategories()
        ]);

    if (profileResult.error) throw profileResult.error;
    profiles = profileResult.data;
    categories = categoryResult.rows;
    categoryManagementAvailable = categoryResult.enabled;

    $('paid-by').replaceChildren();

    profiles.forEach(profile => {
        const option = element('option', profile.full_name);
        option.value = profile.id;
        $('paid-by').appendChild(option);
    });

    $('paid-by').value = currentUser.id;

    renderCategoryOptions('');
}

// Preserve compatibility if the frontend is loaded before the additive
// database release. Only the missing-column error enables the legacy read.
async function readCategories() {
    async function read(columns) {
        const rows = [];
        for (let offset = 0; ; offset += 500) {
            const { data, error } = await db.from('categories')
                .select(columns).order('name').order('id').range(offset, offset + 499);
            if (error) return { error };
            rows.push(...data);
            if (data.length < 500) return { rows };
        }
    }
    let result = await read('id,name,archived');
    if (result.error?.code === '42703' || result.error?.code === 'PGRST204') {
        result = await read('id,name');
        if (result.error) throw result.error;
        return { rows: result.rows, enabled: false };
    }
    if (result.error) throw result.error;
    return { rows: result.rows, enabled: true };
}

function renderCategoryOptions(selected = $('category').value) {
    const select = $('category');
    if (selected === ADD_CATEGORY) selected = categoryChoice;
    selected = String(selected || '');
    const original = String(editingPurchase?.category_id || '');
    select.replaceChildren();

    const blank = element('option', 'Select category');
    blank.value = '';
    select.appendChild(blank);

    categories.forEach(category => {
        const id = String(category.id);
        if (category.archived && id !== selected && id !== original) return;
        const option = element('option', category.name + (category.archived ? ' (archived)' : ''));
        option.value = category.id;
        option.disabled = !!category.archived && id !== original;
        select.appendChild(option);
    });
    if (selected && !categories.some(category => String(category.id) === selected)) {
        const unavailable = element('option', 'Unavailable category');
        unavailable.value = selected;
        unavailable.disabled = true;
        select.appendChild(unavailable);
    }
    if (categoryManagementAvailable) {
        const add = element('option', '+ Add Category');
        add.value = ADD_CATEGORY;
        select.appendChild(add);
    }
    select.value = selected;
    categoryChoice = select.value;
    $('manage-categories').hidden = !categoryManagementAvailable;
}

async function refreshCategories() {
    const request = ++categoryRequest;
    const result = await readCategories();
    if (request !== categoryRequest) return;
    categories = result.rows;
    categoryManagementAvailable = result.enabled;
    renderCategoryOptions();
    message('category-status');
}

function selectedPurchaseCategory() {
    const value = $('category').value;
    if (!value) return null;
    const category = categories.find(row => String(row.id) === value);
    if (!category || (category.archived && String(editingPurchase?.category_id) !== value)) {
        throw new Error('Please select an active category.');
    }
    return category.id;
}

/* ==========================================
   SHARED CATEGORY MANAGEMENT
   ========================================== */

let categoryMode = 'manage';
let categoryOrigin = 'manage';
let categoryTarget = null;
let categoryBusy = false;

function categoryError(error) {
    if (error?.code === '23505') return 'A category with that name already exists. Archived categories can be restored in Manage Categories.';
    if (error?.code === 'PGRST116') return 'This category changed in another session. Close and reopen Manage Categories to refresh.';
    return error?.message || 'Unable to update categories. Please try again.';
}

function setCategoryBusy(busy) {
    categoryBusy = busy;
    for (const id of ['category-name', 'category-save', 'category-close', 'category-add']) {
        $(id).disabled = busy;
    }
    $('category-list').querySelectorAll('button').forEach(button => { button.disabled = busy; });
}

function renderCategoryList() {
    const list = $('category-list');
    list.replaceChildren();
    for (const category of categories) {
        const row = element('div', undefined, 'category-row');
        row.append(element('div', category.name, 'category-row-name'));
        if (category.archived) row.append(element('div', 'Archived', 'category-row-state'));
        const actions = element('div', undefined, 'category-row-actions');
        const rename = element('button', 'Rename');
        rename.type = 'button';
        rename.setAttribute('aria-label', 'Rename ' + category.name);
        rename.addEventListener('click', () => setCategoryMode('rename', category));
        const toggle = element('button', category.archived ? 'Restore' : 'Archive');
        toggle.type = 'button';
        toggle.setAttribute('aria-label', toggle.textContent + ' ' + category.name);
        toggle.addEventListener('click', () => changeCategory(category, { archived: !category.archived }));
        actions.append(rename, toggle);
        row.append(actions);
        list.append(row);
    }
}

function setCategoryMode(mode, target = null) {
    categoryMode = mode;
    categoryTarget = target;
    const managing = mode === 'manage';
    $('category-title').textContent = managing ? 'Manage Categories' : mode === 'rename' ? 'Rename Category' : 'Add Category';
    $('category-list-panel').hidden = !managing;
    $('category-form').hidden = managing;
    $('category-rename-help').hidden = mode !== 'rename';
    $('category-name').value = target?.name || '';
    $('category-close').textContent = !managing && categoryOrigin === 'manage' ? 'Back' : 'Close';
    message('category-message');
    if (managing) renderCategoryList();
    else $('category-name').focus();
}

async function openCategories(origin) {
    if (!categoryManagementAvailable || categoryBusy) return;
    categoryOrigin = origin;
    setCategoryMode(origin === 'dropdown' ? 'add' : 'manage');
    $('category-dialog').showModal();
    if (origin === 'dropdown') {
        $('category-name').focus();
        return;
    }
    setCategoryBusy(true);
    try {
        await refreshCategories();
        if (!categoryManagementAvailable) throw new Error('Category management is unavailable.');
        renderCategoryList();
    } catch (error) {
        $('category-list').replaceChildren();
        message('category-message', categoryError(error), 'error');
    } finally {
        setCategoryBusy(false);
        $('category-add').focus();
    }
}

function acceptCategory(row) {
    // Invalidate a read that started before the write was committed.
    categoryRequest++;
    categories = [...categories.filter(category => category.id !== row.id), row]
        .sort((first, second) => first.name.localeCompare(second.name));
    renderCategoryOptions();
}

async function writeCategory(target, changes) {
    if (target) {
        // Compare both displayed fields, not just the ID, to avoid silently
        // overwriting another member's intervening changes.
        return db.from('categories').update(changes)
            .eq('id', target.id).eq('name', target.name).eq('archived', target.archived)
            .select('id,name,archived').single();
    }
    return db.from('categories').insert(changes).select('id,name,archived').single();
}

async function changeCategory(target, changes) {
    if (categoryBusy || !categoryManagementAvailable) return;
    setCategoryBusy(true);
    message('category-message', 'Saving category...');
    try {
        const { data, error } = await writeCategory(target, changes);
        if (error) throw error;
        acceptCategory(data);
        if (categoryOrigin === 'dropdown' && !target) {
            renderCategoryOptions(data.id);
            $('category-dialog').close();
            message('category-status', 'Category added.', 'success');
        } else {
            setCategoryMode('manage');
            message('category-message', 'Category saved.', 'success');
        }
    } catch (error) {
        message('category-message', categoryError(error), 'error');
    } finally {
        setCategoryBusy(false);
        if ($('category-dialog').open && categoryMode === 'manage') $('category-add').focus();
    }
}

$('category').addEventListener('change', () => {
    if ($('category').value === ADD_CATEGORY) {
        $('category').value = categoryChoice;
        openCategories('dropdown');
    } else {
        categoryChoice = $('category').value;
        message('category-status');
    }
});
$('manage-categories').addEventListener('click', () => openCategories('manage'));
$('category-add').addEventListener('click', () => setCategoryMode('add'));
$('category-form').addEventListener('submit', event => {
    event.preventDefault();
    const name = $('category-name').value.trim().replace(/\s+/gu, ' ');
    if (!name || [...name].length > 60 || /[\u0000-\u001f\u007f]/u.test(name)) {
        message('category-message', 'Enter a category name between 1 and 60 characters.', 'error');
        return;
    }
    changeCategory(categoryTarget, { name });
});
$('category-close').addEventListener('click', () => {
    if (categoryBusy) return;
    if (categoryOrigin === 'manage' && categoryMode !== 'manage') {
        setCategoryMode('manage');
        $('category-add').focus();
    }
    else $('category-dialog').close();
});
$('category-dialog').addEventListener('cancel', event => {
    if (categoryBusy) event.preventDefault();
});
$('category-dialog').addEventListener('close', () => {
    (categoryOrigin === 'dropdown' ? $('category') : $('manage-categories')).focus();
});

/* ==========================================
   PAGE NAVIGATION
   ========================================== */

function showPage(pageId) {
    document.querySelectorAll('.page').forEach(page => {
        page.hidden = page.id !== pageId;
    });

    document.querySelectorAll('nav button').forEach(button => {
        button.classList.toggle(
            'active',
            button.dataset.page === pageId
        );
    });

    if (pageId === 'history-page') loadHistory();

    if (pageId === 'summary-page') calculateSummary();

    if (pageId === 'add-page') refreshCategories().catch(error => {
        message('category-status', 'Categories could not be refreshed: ' + error.message, 'error');
    });
}

document.querySelectorAll('nav button').forEach(button => {
    button.addEventListener('click', () => {
        showPage(button.dataset.page);
    });
});

/* ==========================================
   RECEIPT UPLOAD
   ========================================== */

async function uploadReceipt(file) {
    if (!file) return null;

    if (!file.type.startsWith('image/')) {
        throw new Error('Please select an image file.');
    }

    if (file.size > 10485760) {
        throw new Error('Receipt must be smaller than 10 MB.');
    }

    const extension = (
        file.name.split('.').pop() || 'jpg'
    ).replace(/[^a-zA-Z0-9]/g, '');

    const path =
        `${currentUser.id}/${crypto.randomUUID()}.${extension}`;

    const { error } = await db.storage
        .from('receipts')
        .upload(path, file, {
            upsert: false,
            contentType: file.type
        });

    if (error) throw error;

    return path;
}

/* ==========================================
   SAVE AND EDIT PURCHASES
   ========================================== */

$('purchase-form').addEventListener('submit', async event => {
    event.preventDefault();

    const button = event.target.querySelector(
        'button[type="submit"]'
    );

    button.disabled = true;

    message('purchase-message', 'Saving purchase...');

    let newReceipt = null;
    let saved = false;

    try {
        const amount = Number($('amount').value);
        const description = $('description').value.trim();

        if (!description || !Number.isFinite(amount)
            || amount <= 0) {
            throw new Error('Enter a valid description and amount.');
        }

        const categoryId = selectedPurchaseCategory();
        const file = $('receipt').files[0];

        if (file) {
            newReceipt = await uploadReceipt(file);
        }

        const purchase = {
            purchase_date: $('purchase-date').value,
            description: description,
            amount: amount,
            category_id: categoryId,
            paid_by: $('paid-by').value,
            split_percentage: 50,
            receipt_path: newReceipt
                || editingPurchase?.receipt_path
                || null
        };

        let result;

        if (editingPurchase) {
            result = await db
                .from('purchases')
                .update(purchase)
                .eq('id', editingPurchase.id)
                .select('id')
                .single();
        } else {
            purchase.entered_by = currentUser.id;

            result = await db
                .from('purchases')
                .insert(purchase)
                .select('id')
                .single();
        }

        if (result.error) throw result.error;

        saved = true;

        let warning = '';

        if (editingPurchase && newReceipt
            && editingPurchase.receipt_path) {

            const { error } = await db.storage
                .from('receipts')
                .remove([editingPurchase.receipt_path]);

            if (error) {
                warning = ' Previous receipt could not be removed.';
            }
        }

        resetPurchaseForm();

        message(
            'purchase-message',
            'Purchase saved successfully!' + warning,
            'success'
        );

    } catch (error) {
        let warning = '';

        if (newReceipt && !saved) {
            const cleanup = await db.storage
                .from('receipts')
                .remove([newReceipt]);

            if (cleanup.error || currentProfile.role !== 'admin') {
                warning = ' An unused receipt may remain in storage.';
            }
        }

        message(
            'purchase-message',
            error.message + warning,
            'error'
        );
    } finally {
        button.disabled = false;
    }
});

function resetPurchaseForm() {
    editingPurchase = null;

    $('purchase-form').reset();
    renderCategoryOptions('');
    $('purchase-date').value = localDate();
    $('paid-by').value = currentUser.id;

    $('add-page').querySelector('h2').textContent =
        'Add Purchase';

    $('purchase-form').querySelector(
        'button[type="submit"]'
    ).textContent = 'Save Purchase';

    $('cancel-edit')?.remove();
}

function editPurchase(purchase) {
    if (currentProfile.role !== 'admin' &&
        purchase.entered_by !== currentUser.id) return;

    editingPurchase = purchase;

    $('purchase-date').value = purchase.purchase_date;
    $('description').value = purchase.description;
    $('amount').value = purchase.amount;
    renderCategoryOptions(purchase.category_id || '');
    $('paid-by').value = purchase.paid_by;
    $('receipt').value = '';

    $('add-page').querySelector('h2').textContent =
        'Edit Purchase';

    $('purchase-form').querySelector(
        'button[type="submit"]'
    ).textContent = 'Update Purchase';

    $('cancel-edit')?.remove();

    const cancel = element('button', 'Cancel Edit');
    cancel.type = 'button';
    cancel.id = 'cancel-edit';

    cancel.addEventListener('click', () => {
        resetPurchaseForm();
        message('purchase-message');
    });

    $('purchase-form').appendChild(cancel);

    message('purchase-message');

    showPage('add-page');
}

/* ==========================================
   RETRIEVE PURCHASES WITH DATE FILTERS
   ========================================== */

async function getPurchases(start, end, ascending = false) {
    if (start && end && start > end) {
        throw new Error('Start date must be before or equal to end date.');
    }

    const purchases = [];
    const pageSize = 500;

    for (let offset = 0; ; offset += pageSize) {
        let query = db.from('purchases')
            .select('*')
            .order('purchase_date', { ascending })
            .order('id', { ascending: true })
            .range(offset, offset + pageSize - 1);

        if (start) {
            query = query.gte('purchase_date', start);
        }

        if (end) {
            query = query.lte('purchase_date', end);
        }

        const { data, error } = await query;

        if (error) throw error;

        purchases.push(...data);

        if (data.length < pageSize) break;
    }

    return purchases;
}

/* ==========================================
   PURCHASE HISTORY
   ========================================== */

let historyRequest = 0;

async function loadHistory() {
    const request = ++historyRequest;
    const start = $('history-start').value;
    const end = $('history-end').value;
    const ascending = $('sort-order').value === 'asc';
    message('history-message', 'Loading history...');
    $('purchase-list').replaceChildren();
    $('history-individual-totals').replaceChildren();

    try {
        const [purchases, paymentResult, categoriesRefreshed] = await Promise.all([
            getPurchases(start, end, ascending),
            getPayments(start, end).then(data => ({ data }), () => ({ data: [], failed: true })),
            refreshCategories().then(() => true, () => false)
        ]);
        if (request !== historyRequest) return;

        const entryTimes = await getPurchaseEntryTimes(purchases).catch(() => null);
        if (request !== historyRequest) return;
        const rows = [
            ...purchases.map(data => ({
                date: data.purchase_date, data,
                render: purchase => renderPurchase(purchase, entryTimes?.get(purchase.id), !!entryTimes)
            })),
            ...paymentResult.data.map(data => ({
                date: data.payment_date, data, render: renderPayment
            }))
        ];
        rows.sort((a, b) => (ascending ? 1 : -1) * a.date.localeCompare(b.date));
        const total = purchases.reduce((sum, purchase) =>
            sum + Math.round(Number(purchase.amount) * 100), 0);
        message('history-message', `${purchases.length} purchases | Total: ${money(total / 100)}`
            + (paymentResult.failed ? ' | Payments unavailable.' : '')
            + (categoriesRefreshed ? '' : ' | Category labels may be out of date.'));
        const byPayer = new Map();
        for (const purchase of purchases) {
            byPayer.set(purchase.paid_by, (byPayer.get(purchase.paid_by) || 0n)
                + BigInt(Math.round(Number(purchase.amount) * 100)));
        }
        renderPaidTotals('history-individual-totals', profiles.map(profile => [
            profile.id, byPayer.get(profile.id) || 0n
        ]));
        rows.forEach(row => row.render(row.data));
    } catch (error) {
        if (request === historyRequest) message('history-message', error.message, 'error');
    }
}

async function getPurchaseEntryTimes(purchases) {
    const times = new Map();
    for (let start = 0; start < purchases.length; start += 500) {
        const { data, error } = await db.rpc('v12_purchase_entry_times', {
            purchase_ids: purchases.slice(start, start + 500).map(purchase => purchase.id)
        });
        if (error) throw error;
        for (const entry of data) times.set(entry.purchase_id, entry.entered_at);
    }
    return times;
}

async function getPayments(start, end) {
    const payments = [];
    let snapshot = null;
    let cursor = null;
    do {
        const { data, error } = await db.rpc('v11_payment_history', {
            date_start: start || null, date_end: end || null,
            snapshot_event: snapshot, before_event: cursor, page_size: 100
        });
        if (error) throw error;
        payments.push(...data.items);
        snapshot = data.snapshot_event;
        cursor = data.next_event;
    } while (cursor);
    return payments;
}

function renderPayment(payment) {
    const card = element('article', undefined, 'purchase-card payment-card');
    const heading = payment.action === 'reverse' ? 'Payment reversed' : 'Payment';
    const header = element('div', undefined, 'purchase-header');
    header.append(
        element('span', heading, 'purchase-description'),
        element('span', formatCents(payment.action === 'reverse'
            ? payment.original_cents : payment.cents), 'purchase-amount')
    );
    card.append(
        header,
        element('div', `${formatDate(payment.payment_date)} (UTC)`, 'purchase-details'),
        element('div', `${personName(payment.payer)} → ${personName(payment.recipient)}`,
            'purchase-details')
    );
    const audit = element('details', undefined, 'payment-audit');
    const events = element('ol');
    const actions = { record: 'Recorded', replace: 'Corrected', reverse: 'Reversed' };
    for (const event of payment.events) {
        const amount = event.action === 'reverse' ? '' : ` · ${formatCents(event.cents)}`;
        const reason = event.reason ? ` · ${event.reason}` : '';
        events.append(element('li', `${actions[event.action]}${amount} · ${personName(event.actor)}`
            + ` · ${householdTime.format(new Date(event.recorded_at))}${reason}`));
    }
    audit.append(element('summary', 'Payment audit history'), events);
    card.append(audit);
    if (payment.action !== 'reverse' &&
        (payment.entered_by === currentUser.id || currentProfile.role === 'admin')) {
        const edit = element('details', undefined, 'payment-edit-actions');
        const label = element('summary', 'Edit');
        const correct = element('button', 'Correct Payment');
        correct.type = 'button';
        correct.addEventListener('click', () => {
            edit.open = false;
            label.focus();
            openPayment(payment);
        });
        edit.append(label, correct);
        card.append(edit);
    }
    $('purchase-list').append(card);
}

function renderPurchase(purchase, enteredAt, entryTimesAvailable) {
    const card = element('article', undefined, 'purchase-card');

    const header = element('div', undefined, 'purchase-header');

    header.append(
        element(
            'span',
            purchase.description,
            'purchase-description'
        ),
        element(
            'span',
            money(purchase.amount),
            'purchase-amount'
        )
    );

    const details = element(
        'div',
        `${formatDate(purchase.purchase_date)} | ` +
        `${categoryName(purchase.category_id)}`,
        'purchase-details'
    );

    const payer = element(
        'div',
        `Paid by: ${personName(purchase.paid_by)}`,
        'purchase-details'
    );

    const entered = element(
        'div',
        `Entered by: ${personName(purchase.entered_by)}`,
        'purchase-details'
    );

    const entry = element('div', 'Entered: ', 'purchase-details');
    entry.append(timestamp(enteredAt, entryTimesAvailable ? 'Not recorded' : 'Unavailable'));

    const actions = element(
        'div', undefined, 'purchase-actions'
    );

    if (purchase.receipt_path) {
        const receiptButton = element('button', 'View Receipt');

        receiptButton.addEventListener('click', async () => {
            receiptButton.disabled = true;

            try {
                const existing = card.querySelector('.receipt-image');

                if (existing) {
                    existing.remove();
                    receiptButton.textContent = 'View Receipt';
                    return;
                }

                const { data, error } = await db.storage
                    .from('receipts')
                    .createSignedUrl(purchase.receipt_path, 300);

                if (error) throw error;

                const img = element('img');
                img.src = data.signedUrl;
                img.alt = 'Purchase receipt';
                img.className = 'receipt-image';

                card.appendChild(img);

                receiptButton.textContent = 'Hide Receipt';

            } catch (error) {
                alert(error.message);
            } finally {
                receiptButton.disabled = false;
            }
        });

        actions.appendChild(receiptButton);
    }

        if (currentProfile.role === 'admin' ||
        purchase.entered_by === currentUser.id) {

        const edit = element('button', 'Edit');

        edit.addEventListener('click', () => {
            editPurchase(purchase);
        });

        actions.appendChild(edit);
    }

    if (currentProfile.role === 'admin') {

        const remove = element(
            'button', 'Delete', 'delete-button'
        );

        remove.addEventListener('click', async () => {
            remove.disabled = true;

            try {
                await deletePurchase(purchase);
            } finally {
                remove.disabled = false;
            }
        });

        actions.appendChild(remove);
    }

    card.append(header, details, payer, entered, entry, actions);

    $('purchase-list').appendChild(card);
}

$('filter-history').addEventListener('click', loadHistory);

$('sort-order').addEventListener('change', loadHistory);

$('clear-history').addEventListener('click', () => {
    $('history-start').value = '';
    $('history-end').value = '';

    loadHistory();
});

/* ==========================================
   DELETE PURCHASE
   ========================================== */

async function deletePurchase(purchase) {
    if (currentProfile.role !== 'admin') return;

    const confirmed = confirm(
        `Delete "${purchase.description}" for ` +
        `${money(purchase.amount)}?\n\n` +
        'This cannot be undone.'
    );

    if (!confirmed) return;

    try {
        const { error } = await db
            .from('purchases')
            .delete()
            .eq('id', purchase.id)
            .select('id')
            .single();

        if (error) throw error;

        let warning = '';

        if (purchase.receipt_path) {
            const result = await db.storage
                .from('receipts')
                .remove([purchase.receipt_path]);

            if (result.error) {
                warning = 'The receipt could not be removed from storage.';
            }
        }

        await loadHistory();

        if (warning) alert(warning);

    } catch (error) {
        alert(error.message);
    }
}

/* ==========================================
   EXPENSE SUMMARY AND 50/50 CALCULATIONS
   ========================================== */

let summaryRequest = 0;

function renderPaidTotals(target, totals) {
    $(target).replaceChildren();
    for (const [id, cents] of totals) {
        const row = element('div', undefined, 'person-total');
        row.append(element('span', `${personName(id)} paid`),
            element('strong', formatCents(cents)));
        $(target).append(row);
    }
}

async function calculateSummary() {
    const request = ++summaryRequest;
    $('record-payment').disabled = true;
    $('settlement-result').textContent = 'Loading outstanding balance…';
    $('last-settled').textContent = 'Loading…';
    $('total-expenses').textContent = 'Loading…';
    $('individual-totals').replaceChildren();
    message('summary-message');

    try {
        const { data, error } = await db.rpc('v12_summary');
        if (error) throw error;
        if (request !== summaryRequest) return;

        renderBalance(data.balance);
        $('last-settled').replaceChildren(timestamp(data.last_settled_at, 'No confirmed settlement'));
        const spending = data.period_spending;
        $('total-expenses').textContent = spending ? formatCents(spending.total_cents) : 'Unavailable';
        if (spending) {
            renderPaidTotals('individual-totals', [
                [data.balance.first_id, spending.first_cents],
                [data.balance.second_id, spending.second_cents]
            ]);
        } else {
            message('summary-message', 'Current-period spending requires a settlement with verified purchase coverage.');
        }
    } catch {
        const balance = await fetchBalance().catch(() => null);
        if (request !== summaryRequest) return;
        renderBalance(balance);
        $('last-settled').textContent = 'Unavailable';
        $('total-expenses').textContent = 'Unavailable';
        message('summary-message', 'Settlement and spending details are unavailable.', 'error');
    }
}

/* ==========================================
   RESTORE EXISTING LOGIN SESSION
   ========================================== */

async function startApp() {
    try {
        const { data, error } = await db.auth.getSession();

        if (error) throw error;

        if (data.session) {
            await initializeApp(data.session.user);
        }

    } catch (error) {
        await db.auth.signOut();

        message('login-message', error.message, 'error');
    }
}

let paymentDraft = null;
let pendingPayment = null;
let savingPayment = false;
let openingPayment = false;

function paymentStorageKey() {
    return `v11-pending-payment:${currentUser.id}`;
}

function restorePendingPayment() {
    try {
        return JSON.parse(sessionStorage.getItem(paymentStorageKey()));
    } catch {
        return null;
    }
}

function validPaymentRequestId(value) {
    return typeof value === 'string' && /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/.test(value);
}

function unidentifiedPaymentRequest() {
    try {
        const key = paymentStorageKey();
        const oldMarker = localStorage.getItem(key);
        if (validPaymentRequestId(oldMarker) && oldMarker !== pendingPayment?.request_id) return oldMarker;
        for (let index = 0; index < localStorage.length; index++) {
            const markerKey = localStorage.key(index);
            if (!markerKey?.startsWith(key + ':')) continue;
            const marker = markerKey.slice(key.length + 1);
            if (validPaymentRequestId(marker) && marker !== pendingPayment?.request_id) return marker;
        }
    } catch {
        // Request IDs can also be entered manually when storage is blocked.
    }
    return null;
}

function clearPaymentMarker(requestId) {
    try {
        const key = paymentStorageKey();
        localStorage.removeItem(key + ':' + requestId);
        if (localStorage.getItem(key) === requestId) localStorage.removeItem(key);
    } catch {
        // The authenticated outcome remains authoritative if storage is blocked.
    }
}

function rememberPayment(request) {
    const previous = pendingPayment;
    pendingPayment = request;
    let persisted = true;
    try {
        if (request) sessionStorage.setItem(paymentStorageKey(), JSON.stringify(request));
        else sessionStorage.removeItem(paymentStorageKey());
    } catch {
        persisted = false;
    }
    if (request) {
        try {
            localStorage.setItem(paymentStorageKey() + ':' + request.request_id, request.request_id);
        } catch {
            persisted = false;
        }
    } else if (previous) {
        clearPaymentMarker(previous.request_id);
    }
    return persisted;
}

function formatCents(value) {
    const absolute = BigInt(value);
    return '$' + (absolute / 100n).toLocaleString('en-US')
        + '.' + (absolute % 100n).toString().padStart(2, '0');
}

async function fetchBalance() {
    const { data, error } = await db.rpc('v11_balance');
    if (error) throw error;
    return data;
}

function renderBalance(state) {
    let result = 'Outstanding balance unavailable.';
    if (state?.active) {
        const balance = BigInt(state.balance);
        const debtor = balance > 0n ? state.second_id : state.first_id;
        const creditor = balance > 0n ? state.first_id : state.second_id;
        result = balance === 0n ? 'No balance owed.'
            : `${personName(debtor)} owes ${personName(creditor)} ${formatCents(balance < 0n ? -balance : balance)}`;
        if (!state.enabled) result += ' Payment recording is paused.';
    }
    $('settlement-result').textContent = result;
    const needsRecovery = unidentifiedPaymentRequest();
    $('record-payment').textContent = pendingPayment ? 'Retry payment request'
        : needsRecovery ? 'Recover Payment Request' : 'Record Payment';
    $('record-payment').disabled = !needsRecovery && !pendingPayment &&
        (!state?.active || !state.enabled || BigInt(state.balance) === 0n);
}

function setPaymentControls(disabled) {
    $('payment-amount').disabled = disabled || !!pendingPayment;
    $('payment-reason').disabled = disabled || !!pendingPayment;
    $('reverse-payment').disabled = disabled || !!pendingPayment;
    $('close-payment').disabled = disabled;
    $('save-payment').disabled = disabled;
    $('save-payment').textContent = pendingPayment ? 'Retry payment request' : 'Save payment';
}

function canStorePaymentRequest(requestId) {
    const key = `v12-payment-storage-probe:${requestId}`;
    try {
        for (const store of [sessionStorage, localStorage]) {
            store.setItem(key, requestId);
            const readable = store.getItem(key) === requestId;
            store.removeItem(key);
            if (!readable) return false;
        }
        return true;
    } catch {
        return false;
    }
}

async function openPayment(payment = null) {
    if (openingPayment || $('payment-dialog').open || $('recovery-dialog').open) return;
    if (!pendingPayment && unidentifiedPaymentRequest()) {
        openRecovery();
        return;
    }
    if (pendingPayment) {
        $('payment-title').textContent = 'Retry Payment Request';
        $('payment-request-id').value = pendingPayment.request_id;
        $('payment-request-details').open = true;
        $('payment-direction').textContent = `${personName(pendingPayment.payer)} · ${formatCents(pendingPayment.cents)}`;
        $('payment-amount').value = formatCents(pendingPayment.cents).replace(/[$,]/g, '');
        $('payment-reason-field').hidden = true;
        $('reverse-payment').hidden = true;
        message('payment-message', 'Confirm the outcome of the same payment request.');
        setPaymentControls(false);
        $('payment-dialog').showModal();
        return;
    }
    openingPayment = true;
    try {
        const state = await fetchBalance();
        const correction = !!payment;
        const balance = state.active ? BigInt(state.balance) : 0n;
        const payer = payment?.payer || (balance > 0n ? state.second_id : state.first_id);
        const recipient = payer === state.first_id ? state.second_id : state.first_id;
        const available = (payer === state.second_id ? balance : -balance)
            + BigInt(payment?.cents || 0);
        if (!state.enabled || (!correction && available <= 0n)) {
            if (correction) message('history-message', 'Payment corrections are paused.', 'error');
            else renderBalance(state);
            return;
        }
        paymentDraft = { payment, payer, available, revision: state.revision, requestId: crypto.randomUUID() };
        $('payment-request-id').value = paymentDraft.requestId;
        $('payment-request-details').open = !canStorePaymentRequest(paymentDraft.requestId);
        $('payment-title').textContent = correction ? 'Correct Payment' : 'Record Payment';
        $('payment-direction').textContent = `${personName(payer)} → ${personName(recipient)}`;
        $('payment-amount').value = formatCents(payment?.cents || available).replace(/[$,]/g, '');
        $('payment-reason').value = '';
        $('payment-reason-field').hidden = !correction;
        $('reverse-payment').hidden = !correction;
        message('payment-message');
        setPaymentControls(false);
        $('payment-dialog').showModal();
    } catch {
        message(payment ? 'history-message' : 'summary-message', 'Payment service unavailable.', 'error');
    } finally {
        openingPayment = false;
    }
}

async function submitPayment(reverse = false) {
    if (savingPayment) return;
    const retrying = !!pendingPayment;
    if (!pendingPayment) {
        if (unidentifiedPaymentRequest()) {
            $('payment-dialog').close();
            openRecovery();
            return;
        }
        const { payment, payer, available, revision, requestId } = paymentDraft;
        const amount = /^(\d+)(?:\.(\d{1,2}))?$/.exec($('payment-amount').value.trim());
        const cents = reverse ? 0n : amount
            ? BigInt(amount[1]) * 100n + BigInt((amount[2] || '').padEnd(2, '0'))
            : 0n;
        const reason = payment ? $('payment-reason').value.trim() : null;
        if (!reverse && (cents <= 0n || cents > available)) {
            message('payment-message', 'Enter a positive amount within the payable balance.', 'error');
            return;
        }
        if (payment && !reason) {
            message('payment-message', 'Enter a correction reason.', 'error');
            return;
        }
        const persisted = rememberPayment({
            request_id: requestId, expected_revision: revision,
            action: reverse ? 'reverse' : payment ? 'replace' : 'record',
            payment_id: payment?.payment_id || null, payer, cents: cents.toString(), reason,
            expected_event: payment?.event_version || null
        });
        if (!persisted && !$('payment-request-details').open) {
            $('payment-request-details').open = true;
            setPaymentControls(false);
            message('payment-message', 'Keep this request ID, then select Save payment again.');
            $('save-payment').textContent = 'Save payment';
            return;
        }
    }
    savingPayment = true;
    setPaymentControls(true);
    try {
        const { error } = await db.rpc('v11_write_payment', pendingPayment);
        if (error) {
            const definiteOutcome = ['PT409', 'PT410'].includes(error.code) ||
                (!retrying && ['22023', '42501', '55000', '40001'].includes(error.code));
            if (definiteOutcome) {
                rememberPayment(null);
                if (['40001', 'PT409', 'PT410'].includes(error.code) || !paymentDraft) {
                    $('payment-dialog').close();
                    if (!$('history-page').hidden) {
                        await loadHistory();
                        message('history-message', error.message, 'error');
                    } else {
                        await calculateSummary();
                        message('summary-message', error.message, 'error');
                    }
                } else {
                    paymentDraft.requestId = crypto.randomUUID();
                    $('payment-request-id').value = paymentDraft.requestId;
                    message('payment-message', error.message, 'error');
                }
                return;
            }
            throw error;
        }
        rememberPayment(null);
        $('payment-dialog').close();
        if (!$('history-page').hidden) await loadHistory();
        if (!$('summary-page').hidden) await calculateSummary();
    } catch {
        $('payment-request-details').open = true;
        message('payment-message',
            'Could not confirm the outcome. Retry this same request or keep its ID for recovery.', 'error');
    } finally {
        savingPayment = false;
        setPaymentControls(false);
    }
}

let checkingRecovery = false;
let unresolvedRequest = null;

function openRecovery() {
    if ($('recovery-dialog').open) return;
    const requestId = unidentifiedPaymentRequest() || pendingPayment?.request_id;
    $('recovery-request-id').value = requestId || '';
    resetRecoveryCheck();
    $('recovery-dialog').showModal();
    if (requestId) resolvePaymentRequest();
}

function resetRecoveryCheck() {
    unresolvedRequest = null;
    $('fence-payment-request').hidden = true;
    message('recovery-message');
}

async function resolvePaymentRequest(fence = false) {
    if (checkingRecovery) return;
    const requestId = $('recovery-request-id').value.trim().toLowerCase();
    if (!validPaymentRequestId(requestId)) {
        message('recovery-message', 'Enter the original request ID.', 'error');
        return;
    }
    if (fence && requestId !== unresolvedRequest) return;
    checkingRecovery = true;
    $('recovery-request-id').disabled = true;
    $('check-payment-request').disabled = true;
    $('fence-payment-request').disabled = true;
    $('close-recovery').disabled = true;
    try {
        const { data, error } = await db.rpc('v11_resolve_request', { request_id: requestId, fence });
        if (error) throw error;
        if (data.status === 'unresolved') {
            unresolvedRequest = requestId;
            $('fence-payment-request').hidden = false;
            message('recovery-message', 'This request has no confirmed outcome and may still be processing. Check again or prevent the original request from taking effect if it has not already completed.');
        } else if (data.status === 'committed' || data.status === 'fenced') {
            resetRecoveryCheck();
            if (pendingPayment?.request_id === requestId) rememberPayment(null);
            else clearPaymentMarker(requestId);
            const actions = { record: 'payment', replace: 'correction', reverse: 'reversal' };
            message('recovery-message', data.status === 'committed'
                ? `The original ${actions[data.action] || 'request'} completed. Check the updated balance and History.`
                : 'The original request cannot take effect. Review the current balance before submitting again.');
            if (!$('history-page').hidden) await loadHistory();
            if (!$('summary-page').hidden) await calculateSummary();
        } else {
            throw new Error('Unknown recovery outcome');
        }
    } catch {
        message('recovery-message', 'Could not confirm the outcome. Keep the original ID and check again.', 'error');
    } finally {
        checkingRecovery = false;
        $('recovery-request-id').disabled = false;
        $('check-payment-request').disabled = false;
        $('fence-payment-request').disabled = false;
        $('close-recovery').disabled = false;
    }
}

$('recover-payment').addEventListener('click', openRecovery);
$('recover-history-payment').addEventListener('click', openRecovery);
$('recover-payment-form').addEventListener('submit', event => {
    event.preventDefault();
    resolvePaymentRequest();
});
$('recovery-request-id').addEventListener('input', resetRecoveryCheck);
$('fence-payment-request').addEventListener('click', () => resolvePaymentRequest(true));
$('close-recovery').addEventListener('click', () => $('recovery-dialog').close());
$('recovery-dialog').addEventListener('cancel', event => {
    if (checkingRecovery) event.preventDefault();
});
$('copy-payment-request').addEventListener('click', async () => {
    const field = $('payment-request-id');
    try {
        await navigator.clipboard.writeText(field.value);
        message('payment-message', 'Request ID copied.');
    } catch {
        field.select();
        message('payment-message', 'Copy the selected request ID.');
    }
});

$('record-payment').addEventListener('click', () => openPayment());
$('payment-form').addEventListener('submit', event => {
    event.preventDefault();
    submitPayment();
});
$('reverse-payment').addEventListener('click', () => submitPayment(true));
$('close-payment').addEventListener('click', () => $('payment-dialog').close());
$('payment-dialog').addEventListener('cancel', event => {
    if (savingPayment) event.preventDefault();
});

startApp();
