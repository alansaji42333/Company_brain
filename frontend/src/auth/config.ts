// Auth0 Universal Login (Authorization Code + PKCE) configuration.
//
// Production: set VITE_AUTH0_DOMAIN + VITE_AUTH0_CLIENT_ID (+
// VITE_AUTH0_AUDIENCE matching the backend's AUTH0_AUDIENCE so the API can
// verify the issued access tokens).
// Google Sign-In: set VITE_GOOGLE_CLIENT_ID (must match backend GOOGLE_CLIENT_ID).
// Dev mode: with neither Auth0 nor Google configured, the paste-a-token flow
// is used when the API is on JWT_SECRET shared-secret mode.

const AUTH0_DOMAIN = import.meta.env.VITE_AUTH0_DOMAIN ?? "";
const AUTH0_CLIENT_ID = import.meta.env.VITE_AUTH0_CLIENT_ID ?? "";
const AUTH0_AUDIENCE = import.meta.env.VITE_AUTH0_AUDIENCE ?? "";
const GOOGLE_CLIENT_ID = import.meta.env.VITE_GOOGLE_CLIENT_ID ?? "";

/** True when the frontend is configured for Auth0 Universal Login. */
export const AUTH0_CONFIGURED = Boolean(AUTH0_DOMAIN && AUTH0_CLIENT_ID);

/** True when the frontend is configured for Google ID-token Sign-In. */
export const GOOGLE_CONFIGURED = Boolean(GOOGLE_CLIENT_ID);

export { GOOGLE_CLIENT_ID };

export const auth0ProviderProps = {
  domain: AUTH0_DOMAIN,
  clientId: AUTH0_CLIENT_ID,
  authorizationParams: {
    redirect_uri: window.location.origin,
    ...(AUTH0_AUDIENCE ? { audience: AUTH0_AUDIENCE } : {}),
    scope: "openid profile email",
  },
};
