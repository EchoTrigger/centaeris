//! Shared envelope for the API's provider credentials. A purpose-specific
//! schema, derivation domain and associated data bind each message to its use.

use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine as _};
use hmac::{Hmac, Mac};
use ring::aead::{Aad, LessSafeKey, Nonce, UnboundKey, AES_256_GCM};
use serde::{de::DeserializeOwned, Deserialize};
use sha2::Sha256;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SealedModelPayload {
    schema: String,
    nonce: String,
    ciphertext: String,
}

// Struct deserialization also accepts positional arrays. Require an object
// before parsing so duplicate and unknown fields stay visible to serde.
fn object<T: DeserializeOwned>(bytes: &[u8]) -> Option<T> {
    if bytes.iter().find(|c| !c.is_ascii_whitespace()) != Some(&b'{') {
        return None;
    }
    serde_json::from_slice(bytes).ok()
}

impl SealedModelPayload {
    pub(crate) fn parse(bytes: &[u8]) -> Option<Self> {
        object(bytes)
    }

    pub(crate) fn open<T: DeserializeOwned>(
        self,
        secret: &[u8],
        schema: &str,
        domain: &[u8],
        aad: &[u8],
    ) -> Option<T> {
        if self.schema != schema || secret.is_empty() {
            return None;
        }
        let nonce = URL_SAFE_NO_PAD.decode(self.nonce).ok()?;
        let nonce = Nonce::try_assume_unique_for_key(&nonce).ok()?;
        let mut body = URL_SAFE_NO_PAD.decode(self.ciphertext).ok()?;
        let mut mac = Hmac::<Sha256>::new_from_slice(secret).ok()?;
        mac.update(domain);
        mac.update(aad);
        let key = UnboundKey::new(&AES_256_GCM, &mac.finalize().into_bytes()).ok()?;
        let plaintext = LessSafeKey::new(key)
            .open_in_place(nonce, Aad::from(aad), &mut body)
            .ok()?;
        object(plaintext)
    }
}
