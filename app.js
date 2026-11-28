/* ==========================================
   SHARED EXPENSES
   Version 1 - Application Logic
   ========================================== */

let currentUser = null;
let currentProfile = null;
let profiles = [];
let categories = [];
let editingPurchase = null;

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

    await loadReferenceData();

    $('welcome-message').textContent =
        `Welcome, ${profile.full_name}`;

    $('purchase-date').value = localDate();

    const today = new Date();

    $('summary-start').value = localDate(
        new Date(today.getFullYear(), today.getMonth(), 1)
    );

    $('summary-end').value = localDate(today);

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

            db.from('categories')
                .select('*')
                .order('name')
        ]);

    if (profileResult.error) throw profileResult.error;
    if (categoryResult.error) throw categoryResult.error;

    profiles = profileResult.data;
    categories = categoryResult.data;

    $('paid-by').replaceChildren();

    profiles.forEach(profile => {
        const option = element('option', profile.full_name);
        option.value = profile.id;
        $('paid-by').appendChild(option);
    });

    $('paid-by').value = currentUser.id;

    $('category').replaceChildren();

    const blank = element('option', 'Select category');
    blank.value = '';
    $('category').appendChild(blank);

    categories.forEach(category => {
        const option = element('option', category.name);
        option.value = category.id;
        $('category').appendChild(option);
    });
}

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

        const file = $('receipt').files[0];

        if (file) {
            newReceipt = await uploadReceipt(file);
        }

        const purchase = {
            purchase_date: $('purchase-date').value,
            description: description,
            amount: amount,
            category_id: $('category').value
                ? Number($('category').value)
                : null,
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
    $('category').value = purchase.category_id || '';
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

async function loadHistory() {
    message('history-message', 'Loading purchases...');

    $('purchase-list').replaceChildren();

    try {
        const purchases = await getPurchases(
            $('history-start').value,
            $('history-end').value,
            $('sort-order').value === 'asc'
        );

        if (!purchases.length) {
            message('history-message', 'No purchases found.');
            return;
        }

        const total = purchases.reduce(
            (sum, purchase) =>
                sum + Math.round(Number(purchase.amount) * 100),
            0
        );

        message(
            'history-message',
            `${purchases.length} purchases | Total: ${money(total / 100)}`
        );

        purchases.forEach(renderPurchase);

    } catch (error) {
        message('history-message', error.message, 'error');
    }
}

function renderPurchase(purchase) {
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
        actions.append(edit, remove);
    }

    card.append(header, details, payer, entered, actions);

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

async function calculateSummary() {
    $('summary-results').hidden = true;

    message('summary-message', 'Calculating...');

    try {
        const start = $('summary-start').value;
        const end = $('summary-end').value;

        if (!start || !end) {
            throw new Error('Please select both dates.');
        }

        const purchases = await getPurchases(start, end);

        const totals = new Map(
            profiles.map(profile => [profile.id, 0])
        );

        let total = 0;

        purchases.forEach(purchase => {
            const cents = Math.round(
                Number(purchase.amount) * 100
            );

            total += cents;

            totals.set(
                purchase.paid_by,
                (totals.get(purchase.paid_by) || 0) + cents
            );
        });

        $('total-expenses').textContent = money(total / 100);

        $('individual-totals').replaceChildren();

        profiles.forEach(profile => {
            const row = element(
                'div', undefined, 'person-total'
            );

            row.append(
                element('span', `${profile.full_name} paid`),
                element(
                    'strong',
                    money(totals.get(profile.id) / 100)
                )
            );

            $('individual-totals').appendChild(row);
        });

        const share = total / 2;

        $('individual-share').textContent =
            money(share / 100);

        if (profiles.length === 2) {
            const first = profiles[0];
            const second = profiles[1];

            const difference =
                totals.get(first.id) - totals.get(second.id);

            const settlement = Math.round(
                Math.abs(difference) / 2
            );

            if (settlement === 0) {
                $('settlement-result').textContent =
                    'No balance owed.';
            } else if (difference > 0) {
                $('settlement-result').textContent =
                    `${second.full_name} owes ${first.full_name} ` +
                    money(settlement / 100);
            } else {
                $('settlement-result').textContent =
                    `${first.full_name} owes ${second.full_name} ` +
                    money(settlement / 100);
            }

        } else if (profiles.length === 1) {
            $('settlement-result').textContent =
                `Second participant owes ${profiles[0].full_name} ` +
                money(Math.round(share) / 100);

        } else {
            $('settlement-result').textContent =
                'This app requires two participants.';
        }

        message(
            'summary-message',
            `${purchases.length} purchases | ` +
            `${formatDate(start)} – ${formatDate(end)}`
        );

        $('summary-results').hidden = false;

    } catch (error) {
        message('summary-message', error.message, 'error');
    }
}

$('calculate-summary').addEventListener(
    'click',
    calculateSummary
);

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

startApp();
