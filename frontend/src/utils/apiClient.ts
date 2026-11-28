import API_URL from './apiUrl';

/* ─────────────────────────────────────────────────────────────
   API session handling

   The backend authenticates with httpOnly session cookies, so every call to
   the API must send credentials. Rather than editing every fetch() call site,
   installApiClient() wraps window.fetch once: requests to API_URL get
   `credentials: 'include'`, and a 401 on a protected call clears the cached
   profile (the session expired or predates cookie sessions) and sends the
   visitor to the right login page.
───────────────────────────────────────────────────────────── */

export const USER_KEY = 'proextract_user';
export const STAFF_KEY = 'proextract_staff';

// Calls where a 401 is an expected answer (bad password, wrong OTP…), not an expired session.
const AUTH_PATHS = ['/login', '/register', '/verify-otp', '/staff/login', '/staff/register',
    '/staff/forgot-password', '/staff/reset-password', '/api/auth/', '/logout', '/me'];

/** True when the cached profile is an Atperf staff member's tool account. */
function cachedUserIsStaffAccount(): boolean {
    try {
        return !!JSON.parse(localStorage.getItem(USER_KEY) || 'null')?.staff_id;
    } catch {
        return false;
    }
}

/**
 * Staff use the StrAP tools through their own tool account: the server answers
 * /me for it as soon as a staff session exists. Caches it like a client login.
 */
export async function loadStaffToolAccount(): Promise<boolean> {
    try {
        const res = await fetch(`${API_URL}/me`);
        if (!res.ok) return false;
        localStorage.setItem(USER_KEY, JSON.stringify(await res.json()));
        return true;
    } catch {
        return false;
    }
}

const urlOf = (input: RequestInfo | URL) =>
    typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;

export function installApiClient() {
    const nativeFetch = window.fetch.bind(window);

    window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = urlOf(input);
        if (!url.startsWith(API_URL)) return nativeFetch(input, init);

        const res = await nativeFetch(input, { credentials: 'include', ...init });

        const path = url.slice(API_URL.length).split('?')[0];
        if (res.status === 401 && !AUTH_PATHS.some(p => path.startsWith(p))) {
            const hadStaff = !!localStorage.getItem(STAFF_KEY);
            const hadUser = !!localStorage.getItem(USER_KEY);
            const staffOnly = hadStaff && (!hadUser || cachedUserIsStaffAccount());
            if (hadStaff || hadUser) {
                localStorage.removeItem(USER_KEY);
                localStorage.removeItem(STAFF_KEY);
                const back = encodeURIComponent(window.location.pathname + window.location.search);
                window.location.assign(staffOnly ? '/staff/login' : `/login?redirect=${back}`);
            }
        }
        return res;
    };
}

/** End the server session(s) and clear the cached profile. */
export async function logout(kind: 'user' | 'staff' | 'all' = 'user') {
    // A staff member's tool account only exists through the staff session: end both together.
    if (cachedUserIsStaffAccount()) kind = 'all';
    const calls: Promise<unknown>[] = [];
    if (kind !== 'staff') {
        localStorage.removeItem(USER_KEY);
        calls.push(fetch(`${API_URL}/logout`, { method: 'POST' }).catch(() => undefined));
    }
    if (kind !== 'user') {
        localStorage.removeItem(STAFF_KEY);
        calls.push(fetch(`${API_URL}/staff/logout`, { method: 'POST' }).catch(() => undefined));
    }
    await Promise.all(calls);
}
