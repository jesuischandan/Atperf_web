import { STAFF_KEY } from './apiClient';

/* Staff roles that may see client accounts, companies, the staff list and
   every client's tool data. "member" is content only (mirrors the backend). */
export const CLIENT_DATA_ROLES = ['collaborator', 'developer', 'admin', 'super_admin'];

export function staffCanSeeClientData(): boolean {
    try {
        const staff = JSON.parse(localStorage.getItem(STAFF_KEY) || 'null');
        return !!staff && CLIENT_DATA_ROLES.includes(staff.internal_role);
    } catch {
        return false;
    }
}
