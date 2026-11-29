# Authentication

OpenChargeback uses session-based authentication with bcrypt password hashing.

## User Sources

Users can be defined in two places:

### 1. Configuration File Users

Defined in `config.yaml`, primarily for bootstrap and recovery:

```yaml
web:
  users:
    admin:
      email: admin@example.edu
      display_name: Admin User
      password_hash: "$2b$12$..."
      role: admin
      recovery: true  # Always uses config auth, bypasses DB
```

**Recovery mode**: When `recovery: true`, this user always authenticates against the config file, even if a database user with the same email exists. Use for emergency lockout recovery.

### 2. Database Users

Managed through the web interface (admin only). Stored in the `users` table with:
- Email (unique identifier)
- Display name
- bcrypt password hash
- Role
- Created/updated timestamps

Database users override config users (unless config user has `recovery: true`).

## Password Security

### Hashing

Passwords are hashed using bcrypt with automatic salt generation:

```python
import bcrypt
hash = bcrypt.hashpw(b"password", bcrypt.gensalt()).decode()
# Result: $2b$12$<your-own-unique-hash>  (never reuse a hash from the docs)
```

The `$2b$12$` prefix indicates:
- `$2b$` - bcrypt algorithm
- `$12$` - cost factor (2^12 iterations)

### Password Requirements

Configurable policy for database users:

```yaml
web:
  password_requirements:
    min_length: 8
    require_uppercase: false
    require_lowercase: false
    require_numbers: false
    require_special_chars: false
```

When requirements are tightened, existing users are prompted to update their passwords on next login if they don't meet the new policy.

## Session Management

### Session Lifecycle

1. User submits credentials
2. Server validates password against bcrypt hash
3. Session data is serialized, signed with `secret_key`, and stored in a client-side cookie (Starlette SessionMiddleware with itsdangerous signing)
4. Cookie signature is validated on each request — tampered cookies are rejected
5. Session expires after `session_lifetime_hours`

Each login binds the session to two things, so it can be taken back even
though nothing about it is stored server-side:

- **A per-login id.**  Logout records it as revoked (`revoked_sessions`
  table), so a copy of the cookie stops working too.  Only that login ends:
  logging out in one browser leaves the account's other sessions alone.
- **A fingerprint of the password hash.**  Any change to the hash — a
  self-service change, an admin reset, or an edited `config.yaml` re-synced at
  startup — ends every session on the account.

A refused session is logged as `auth.session_invalidated` with its reason, and
cleared rather than re-signed.

### Configuration

```yaml
web:
  session_lifetime_hours: 8  # Session timeout
  secret_key: ${WEB_SECRET_KEY}  # For session signing
```

### Session Security

- Sessions are client-side signed cookies (Starlette SessionMiddleware, not JWT)
- Cookie contents are signed with `secret_key` — the app refuses to start without a real key
- Cookie is HTTP-only (not accessible to JavaScript)
- Cookie is Secure when `https_only` is enabled (default in production, disabled only in dev_mode)
- SameSite=lax keeps an unrelated site's POST from carrying the cookie

### Cross-Site Request Forgery

SameSite alone isn't enough.  "Site" means the registrable domain, so every
page on every host under your institution's domain counts as the same site:
an XSS on any of them could submit OpenChargeback's forms as whoever is
logged in.

So every state-changing request (POST, PUT, PATCH, DELETE) must name this
host in its `Origin` header, or in `Referer` if `Origin` is absent.  Anything
else gets a 403 and an `auth.cross_origin_refused` audit event.  A request
with neither header is allowed: browsers always send `Origin` on a POST, so
it comes from a script or curl, which a forged form can't be.

If a reverse proxy rewrites the `Host` header, the app sees a different name
than the browser used, and every form post is refused.  Name the address
browsers actually use:

```yaml
web:
  trusted_origins:
    - https://chargeback.example.edu
```

## Roles and Permissions

| Role | Permissions |
|------|-------------|
| `admin` | Full access: import data, manage periods, generate/send statements, all operations |
| `reviewer` | Approve and reject flagged charges, export journals, resend failed statement emails |
| `viewer` | Read-only access to all data |

### Permission Matrix

| Action | admin | reviewer | viewer |
|--------|-------|----------|--------|
| View dashboard | ✓ | ✓ | ✓ |
| View charges | ✓ | ✓ | ✓ |
| Import data | ✓ | ✗ | ✗ |
| Review charges | ✓ | ✓ | ✗ |
| Generate statements | ✓ | ✗ | ✗ |
| Send statements | ✓ | ✗ | ✗ |
| Resend a failed statement email | ✓ | ✓ | ✗ |
| Export journals | ✓ | ✓ | ✗ |
| Close periods | ✓ | ✗ | ✗ |
| Finalize periods | ✓ | ✗ | ✗ |
| Manage users | ✓ | ✗ | ✗ |
| Change settings | ✓ | ✗ | ✗ |

## Authentication Flow

```
┌─────────────────┐
│   Login Form    │
└────────┬────────┘
         │
         ▼
┌─────────────────┐     ┌─────────────────┐
│  Check Config   │────▶│  Recovery User? │
│     Users       │     │    (bypass DB)  │
└────────┬────────┘     └────────┬────────┘
         │                       │
         ▼                       ▼
┌─────────────────┐     ┌─────────────────┐
│  Check Database │     │ Validate bcrypt │
│     Users       │     │     Hash        │
└────────┬────────┘     └────────┬────────┘
         │                       │
         ▼                       ▼
┌─────────────────┐     ┌─────────────────┐
│ Validate bcrypt │────▶│ Create Session  │
│     Hash        │     │   Set Cookie    │
└─────────────────┘     └─────────────────┘
```

## Best Practices

### For Administrators

1. **Use strong passwords**: Minimum 12 characters, mix of types
2. **Rotate secret key**: If compromised, all sessions are invalidated
3. **Limit admin accounts**: Only those who need full access
4. **Review login logs**: Monitor for failed attempts
5. **Use recovery user sparingly**: Only for lockout recovery

### For Users

1. **Use unique passwords**: Don't reuse from other systems
2. **Log out when done**: Especially on shared computers
3. **Report suspicious activity**: Unexpected password prompts, etc.

## Lockout Recovery

If all admin accounts are locked out:

1. Add a recovery user to `config.yaml`:
   ```yaml
   web:
     users:
       recovery:
         email: recovery@example.edu
         display_name: Recovery Admin
         password_hash: "$2b$12$..."  # Generate fresh hash
         role: admin
         recovery: true
   ```

2. Restart the application

3. Log in with recovery account

4. Reset passwords or create new admin users

5. Remove or disable recovery user when done
