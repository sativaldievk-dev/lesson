"use strict";

const swaggerSettings = {{ settings|safe }};
const schemaAuthNames = {{ schema_auth_names|safe }};
let schemaAuthFailed = false;
const plugins = [];

const reloadSchemaOnAuthChange = () => {
  return {
    statePlugins: {
      auth: {
        wrapActions: {
          authorizeOauth2:(ori) => (...args) => {
            schemaAuthFailed = false;
            setTimeout(() => ui.specActions.download());
            return ori(...args);
          },
          authorize: (ori) => (...args) => {
            schemaAuthFailed = false;
            setTimeout(() => ui.specActions.download());
            return ori(...args);
          },
          logout: (ori) => (...args) => {
            schemaAuthFailed = false;
            setTimeout(() => ui.specActions.download());
            return ori(...args);
          },
        },
      },
    },
  };
};

if (schemaAuthNames.length > 0) {
  plugins.push(reloadSchemaOnAuthChange);
}

const uiInitialized = () => {
  try {
    ui;
    return true;
  } catch {
    return false;
  }
};

const isSchemaUrl = (url) => {
  if (!uiInitialized()) {
    return false;
  }
  return url === new URL(ui.getConfigs().url, document.baseURI).href;
};

const responseInterceptor = (response, ...args) => {
  if (!response.ok && isSchemaUrl(response.url)) {
    console.warn("schema request received '" + response.status + "'. disabling credentials for schema till logout.");
    if (!schemaAuthFailed) {
      // only retry once to prevent endless loop.
      schemaAuthFailed = true;
      setTimeout(() => ui.specActions.download());
    }
  }
  return response;
};

const injectAuthCredentials = (request) => {
  let authorized;
  if (uiInitialized()) {
    const state = ui.getState().get("auth").get("authorized");
    if (state !== undefined && Object.keys(state.toJS()).length !== 0) {
      authorized = state.toJS();
    }
  } else if (![undefined, "{}"].includes(localStorage.authorized)) {
    authorized = JSON.parse(localStorage.authorized);
  }
  if (authorized === undefined) {
    return;
  }
  for (const authName of schemaAuthNames) {
    const authDef = authorized[authName];
    if (authDef === undefined || authDef.schema === undefined) {
      continue;
    }
    if (authDef.schema.type === "http" && authDef.schema.scheme === "bearer") {
      request.headers["Authorization"] = "Bearer " + authDef.value;
      return;
    } else if (authDef.schema.type === "http" && authDef.schema.scheme === "basic") {
      request.headers["Authorization"] = "Basic " + btoa(authDef.value.username + ":" + authDef.value.password);
      return;
    } else if (authDef.schema.type === "apiKey" && authDef.schema.in === "header") {
      request.headers[authDef.schema.name] = authDef.value;
      return;
    } else if (authDef.schema.type === "oauth2" && authDef.token.token_type === "Bearer") {
      request.headers["Authorization"] = `Bearer ${authDef.token.access_token}`;
      return;
    }
  }
};

const requestInterceptor = (request, ...args) => {
  try {
    const requestUrl = new URL(request.url, window.location.href);
    if (
      requestUrl.origin === window.location.origin
      && requestUrl.pathname === "/api/me/"
      && request.method?.toUpperCase() === "GET"
    ) {
      const accessToken = sessionStorage.getItem("access");
      const tokenAvailable = Boolean(accessToken);
      console.info("[swagger-auth] GET /api/me/ access token available:", tokenAvailable);
      if (tokenAvailable) {
        request.headers = request.headers || {};
        request.headers.Authorization = `Bearer ${accessToken}`;
        console.info("[swagger-auth] GET /api/me/ Authorization header attached:", true);
        showAuthStatus("Access JWT подключён к GET /api/me/.");
      } else {
        showAuthStatus("Access JWT не найден в этой вкладке. Войдите через /login/ и откройте Swagger в той же вкладке.", true);
      }
    }
  } catch (error) {
    console.warn("[swagger-auth] could not prepare Authorization for GET /api/me/.");
    showAuthStatus("Не удалось подготовить Authorization для GET /api/me/. Проверьте настройки вкладки.", true);
  }

  if (request.loadSpec && schemaAuthNames.length > 0 && !schemaAuthFailed) {
    try {
      injectAuthCredentials(request);
    } catch (e) {
      console.error("schema auth injection failed with error: ", e);
    }
  }
  // selectively omit adding headers to mitigate CORS issues.
  if (!["GET", undefined].includes(request.method) && request.credentials === "same-origin") {
    request.headers["{{ csrf_header_name }}"] = "{{ csrf_token }}";
  }
  return request;
};

let ui;
const configuredOnComplete = swaggerSettings.onComplete;
let sessionTokenDiagnosticWritten = false;
const showAuthStatus = (message, isError = false) => {
  let status = document.getElementById("swagger-auth-status");
  if (!status) {
    status = document.createElement("p");
    status.id = "swagger-auth-status";
    status.setAttribute("role", "status");
    status.style.cssText = "margin: 12px auto; padding: 10px 16px; max-width: 1100px; font: 14px Arial,sans-serif; border-radius: 4px;";
    const swaggerRoot = document.getElementById("swagger-ui");
    if (swaggerRoot) {
      swaggerRoot.before(status);
    } else {
      document.body.prepend(status);
    }
  }
  status.textContent = message;
  status.style.color = isError ? "#8b1e1e" : "#176b3a";
  status.style.backgroundColor = isError ? "#fff1f0" : "#edfbf2";
};

const preauthorizeFromCurrentTab = () => {
  if (typeof configuredOnComplete === "function") {
    configuredOnComplete();
  }

  let accessToken;
  try {
    accessToken = sessionStorage.getItem("access");
  } catch (error) {
    if (!sessionTokenDiagnosticWritten) {
      console.warn("[swagger-auth] sessionStorage is unavailable; access token was not read.");
      sessionTokenDiagnosticWritten = true;
    }
    showAuthStatus("Не удалось прочитать sessionStorage. Откройте Swagger в той же вкладке, где выполнен вход.", true);
    return;
  }
  if (!sessionTokenDiagnosticWritten) {
    console.info("[swagger-auth] current origin:", window.location.origin);
    console.info("[swagger-auth] access token available in this tab and origin:", Boolean(accessToken));
    sessionTokenDiagnosticWritten = true;
  }
  if (!accessToken) {
    showAuthStatus("Access JWT не найден в этой вкладке. Войдите через /login/ и вернитесь в Swagger в той же вкладке.", true);
    return;
  }

  const spec = ui.specSelectors.specJson().toJS();
  const securitySchemes = spec.components?.securitySchemes || {};
  const meOperation = spec.paths?.["/api/me/"]?.get;
  const securityRequirements = meOperation?.security ?? spec.security ?? [];
  const requiredSchemeNames = securityRequirements.flatMap((requirement) => Object.keys(requirement));
  console.info("[swagger-auth] OpenAPI schemes required by /api/me/:", requiredSchemeNames);
  console.info("[swagger-auth] Swagger view schema auth names:", schemaAuthNames);
  const bearerAuthName = requiredSchemeNames.find((name) => {
    const scheme = securitySchemes[name];
    return scheme && scheme.type === "http" && scheme.scheme === "bearer";
  });
  console.info("[swagger-auth] Bearer scheme required by /api/me/:", bearerAuthName || "not found");
  if (!bearerAuthName) {
    showAuthStatus("В OpenAPI не найдена Bearer-схема для GET /api/me/.", true);
    return;
  }

  if (typeof ui.preauthorizeApiKey !== "function") {
    console.warn("[swagger-auth] Swagger UI preauthorizeApiKey is unavailable.");
    showAuthStatus("Swagger UI не поддерживает автоматическую Bearer-авторизацию. Обновите Swagger UI assets.", true);
    return;
  }

  try {
    const authorized = ui.getState().get("auth").get("authorized").toJS();
    if (authorized[bearerAuthName]?.value !== accessToken) {
      ui.preauthorizeApiKey(bearerAuthName, accessToken);
    }
    window.setTimeout(() => {
      const currentAuthorization = ui.getState().get("auth").get("authorized").toJS();
      console.info(
        "[swagger-auth] Bearer authorization active:",
        currentAuthorization[bearerAuthName]?.value === accessToken
      );
      showAuthStatus(
        currentAuthorization[bearerAuthName]?.value === accessToken
          ? "Swagger авторизован access JWT; запросы /api/me/ будут содержать Bearer-заголовок."
          : "Swagger не подтвердил Bearer-авторизацию. Перезагрузите /api/docs/ в этой вкладке.",
        currentAuthorization[bearerAuthName]?.value !== accessToken
      );
    }, 0);
  } catch (error) {
    console.warn("[swagger-auth] Bearer preauthorization failed; token value was not logged.");
    showAuthStatus("Не удалось автоматически авторизовать Swagger. Токен не выведен в консоль.", true);
  }
};

ui = SwaggerUIBundle({
  url: "{{ schema_url|escapejs }}",
  dom_id: "#swagger-ui",
  presets: [SwaggerUIBundle.presets.apis],
  plugins,
  layout: "BaseLayout",
  requestInterceptor,
  responseInterceptor,
  ...swaggerSettings,
  onComplete: preauthorizeFromCurrentTab,
});

{% if oauth2_config %}ui.initOAuth({{ oauth2_config|safe }});{% endif %}
