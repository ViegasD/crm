export interface SignupSession {
  appId: string;
  configId: string;
  graphVersion: string;
  state: string;
}

type FacebookSDK = {
  init: (options: { appId: string; version: string; cookie: boolean; xfbml: boolean }) => void;
  login: (callback: (result: { authResponse?: { code?: string } }) => void, options: object) => void;
};

type FacebookWindow = Window & { FB?: FacebookSDK };
const allowedOrigins = new Set(["https://www.facebook.com", "https://web.facebook.com", "https://facebook.com"]);
let sdkPromise: Promise<FacebookSDK> | undefined;

export function prepareWhatsAppSignup(session: SignupSession) {
  if (!sdkPromise) {
    sdkPromise = new Promise<FacebookSDK>((resolve, reject) => {
      const source = window as FacebookWindow;
      if (source.FB) { resolve(source.FB); return; }
      const script = document.createElement("script");
      script.src = "https://connect.facebook.net/pt_BR/sdk.js";
      script.async = true;
      script.crossOrigin = "anonymous";
      const timeout = window.setTimeout(() => {
        script.remove();
        reject(new Error("Não foi possível carregar a conexão com a Meta."));
      }, 12000);
      script.onload = () => {
        window.clearTimeout(timeout);
        if (source.FB) resolve(source.FB);
        else reject(new Error("Não foi possível iniciar a conexão com a Meta."));
      };
      script.onerror = () => {
        window.clearTimeout(timeout);
        script.remove();
        reject(new Error("Não foi possível carregar a conexão com a Meta."));
      };
      document.head.appendChild(script);
    }).catch((error) => { sdkPromise = undefined; throw error; });
  }
  return sdkPromise.then((sdk) => {
    sdk.init({ appId: session.appId, version: session.graphVersion, cookie: false, xfbml: false });
    return sdk;
  });
}

export function openWhatsAppSignup(sdk: FacebookSDK, session: SignupSession, signal: AbortSignal) {
  return new Promise<{ code: string; state: string; waba_id: string; phone_number_id: string }>((resolve, reject) => {
    let code: string | undefined;
    let selection: { waba_id: string; phone_number_id: string } | undefined;
    const cleanup = () => {
      window.clearTimeout(timeout);
      window.removeEventListener("message", receive);
      signal.removeEventListener("abort", cancel);
    };
    const fail = (message: string) => { cleanup(); reject(new Error(message)); };
    const cancel = () => fail("Conexão cancelada.");
    const complete = () => {
      if (!code || !selection || signal.aborted) return;
      cleanup();
      resolve({ code, state: session.state, ...selection });
    };
    function receive(event: MessageEvent) {
      if (!allowedOrigins.has(event.origin)) return;
      let data;
      try { data = typeof event.data === "string" ? JSON.parse(event.data) : event.data; }
      catch { return; }
      if (data?.type !== "WA_EMBEDDED_SIGNUP") return;
      if (data.event === "CANCEL") { cancel(); return; }
      if (data.event === "ERROR") { fail("A Meta não concluiu a conexão. Tente novamente."); return; }
      if (!["FINISH", "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING", "FINISH_ONLY_WABA"].includes(data.event)) return;
      const waba = data.data?.waba_id;
      const phone = data.data?.phone_number_id;
      if (typeof waba !== "string" || !/^[0-9]{1,32}$/.test(waba) ||
          typeof phone !== "string" || !/^[0-9]{1,32}$/.test(phone)) {
        fail("Selecione um número de WhatsApp na Meta para continuar.");
        return;
      }
      selection = { waba_id: waba, phone_number_id: phone };
      complete();
    }
    const timeout = window.setTimeout(() => fail("A autorização expirou. Inicie a conexão novamente."), 180000);
    if (signal.aborted) { cancel(); return; }
    signal.addEventListener("abort", cancel, { once: true });
    window.addEventListener("message", receive);
    try {
      sdk.login((result) => {
        code = result.authResponse?.code;
        if (!code) { cancel(); return; }
        complete();
      }, {
        config_id: session.configId, state: session.state,
        response_type: "code", override_default_response_type: true, extras: { setup: {} },
      });
    } catch {
      fail("Não foi possível abrir a Meta. Confira as permissões de pop-up e tente novamente.");
    }
  });
}
