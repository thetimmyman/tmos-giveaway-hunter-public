//! Pure-Rust Fernet symmetric encryption compatible with Python's `cryptography.fernet.Fernet`.
//!
//! Used to encrypt `gh_profile.private_fields` at rest in PostgreSQL so Rust and
//! Python deployments share the exact same `GH_PROFILE_KEY` and database schema.

use aes::cipher::{block_padding::Pkcs7, BlockDecryptMut, BlockEncryptMut, KeyIvInit};
use base64::{engine::general_purpose::URL_SAFE, Engine as _};
use chrono::Utc;
use hmac::{Hmac, Mac};
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;
use uuid::Uuid;

use crate::error::StoreError;

type Aes128CbcEnc = cbc::Encryptor<aes::Aes128>;
type Aes128CbcDec = cbc::Decryptor<aes::Aes128>;
type HmacSha256 = Hmac<Sha256>;

const FERNET_VERSION: u8 = 0x80;

#[derive(Clone)]
pub struct FernetCipher {
    signing_key: [u8; 16],
    encryption_key: [u8; 16],
}

impl std::fmt::Debug for FernetCipher {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("FernetCipher")
            .field("key", &"<redacted>")
            .finish()
    }
}

impl FernetCipher {
    /// Parse a standard 32-byte URL-safe base64 Fernet key (same format as `GH_PROFILE_KEY`).
    pub fn from_key(key: &str) -> Result<Self, StoreError> {
        let raw = URL_SAFE
            .decode(key.trim().as_bytes())
            .map_err(|_| StoreError::database("Invalid GH_PROFILE_KEY: not valid urlsafe base64"))?;
        if raw.len() != 32 {
            return Err(StoreError::database(
                "Invalid GH_PROFILE_KEY: must decode to exactly 32 bytes",
            ));
        }
        let mut signing_key = [0u8; 16];
        let mut encryption_key = [0u8; 16];
        signing_key.copy_from_slice(&raw[..16]);
        encryption_key.copy_from_slice(&raw[16..]);
        Ok(Self {
            signing_key,
            encryption_key,
        })
    }

    /// Generate a fresh random 32-byte URL-safe base64 Fernet key (for tests/setup).
    pub fn generate_key() -> String {
        let a = Uuid::new_v4();
        let b = Uuid::new_v4();
        let c = Uuid::new_v4();
        let mut h = Sha256::new();
        h.update(a.as_bytes());
        h.update(b.as_bytes());
        h.update(c.as_bytes());
        let key_bytes = h.finalize();
        URL_SAFE.encode(key_bytes)
    }

    /// Encrypt plaintext bytes into a Fernet token string.
    pub fn encrypt(&self, plaintext: &[u8]) -> Result<String, StoreError> {
        let mut iv_hasher = Sha256::new();
        iv_hasher.update(Uuid::new_v4().as_bytes());
        iv_hasher.update(Uuid::new_v4().as_bytes());
        let iv_digest = iv_hasher.finalize();
        let mut iv = [0u8; 16];
        iv.copy_from_slice(&iv_digest[..16]);

        let now_secs = Utc::now().timestamp().max(0) as u64;

        let mut buf = vec![0u8; plaintext.len() + 16];
        buf[..plaintext.len()].copy_from_slice(plaintext);
        let ciphertext = Aes128CbcEnc::new(&self.encryption_key.into(), &iv.into())
            .encrypt_padded_mut::<Pkcs7>(&mut buf, plaintext.len())
            .map_err(|_| StoreError::database("Fernet encryption failed"))?;

        let mut token = Vec::with_capacity(1 + 8 + 16 + ciphertext.len() + 32);
        token.push(FERNET_VERSION);
        token.extend_from_slice(&now_secs.to_be_bytes());
        token.extend_from_slice(&iv);
        token.extend_from_slice(ciphertext);

        let mut mac = <HmacSha256 as Mac>::new_from_slice(&self.signing_key)
            .map_err(|_| StoreError::database("Fernet HMAC init failed"))?;
        mac.update(&token);
        let tag = mac.finalize().into_bytes();
        token.extend_from_slice(&tag);

        Ok(URL_SAFE.encode(&token))
    }

    /// Decrypt and verify a Fernet token string.
    pub fn decrypt(&self, token: &str) -> Result<Vec<u8>, StoreError> {
        let raw = URL_SAFE
            .decode(token.trim().as_bytes())
            .map_err(|_| StoreError::database("Invalid Fernet token encoding"))?;
        // 1 (version) + 8 (ts) + 16 (iv) + >=16 (ciphertext) + 32 (hmac) = 73 minimum
        if raw.len() < 73 || raw[0] != FERNET_VERSION {
            return Err(StoreError::database("Invalid Fernet token structure"));
        }
        let payload_len = raw.len() - 32;
        let (payload, provided_mac) = raw.split_at(payload_len);

        let mut mac = <HmacSha256 as Mac>::new_from_slice(&self.signing_key)
            .map_err(|_| StoreError::database("Fernet HMAC init failed"))?;
        mac.update(payload);
        let expected_mac = mac.finalize().into_bytes();
        if expected_mac.as_slice().ct_eq(provided_mac).unwrap_u8() != 1 {
            return Err(StoreError::database("Fernet HMAC verification failed"));
        }

        let mut iv = [0u8; 16];
        iv.copy_from_slice(&payload[9..25]);
        let mut ct = payload[25..].to_vec();
        let plaintext = Aes128CbcDec::new(&self.encryption_key.into(), &iv.into())
            .decrypt_padded_mut::<Pkcs7>(&mut ct)
            .map_err(|_| StoreError::database("Fernet decryption padding error"))?;
        Ok(plaintext.to_vec())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fernet_roundtrip_and_tamper_detection() {
        let key = FernetCipher::generate_key();
        let cipher = FernetCipher::from_key(&key).unwrap();
        let token = cipher.encrypt(br#"{"email":"alex@example.com"}"#).unwrap();
        let plain = cipher.decrypt(&token).unwrap();
        assert_eq!(plain, br#"{"email":"alex@example.com"}"#);

        // Tampering with token must fail HMAC check
        let mut tampered = URL_SAFE.decode(token.as_bytes()).unwrap();
        let last = tampered.len() - 1;
        tampered[last] ^= 0x01;
        let bad_token = URL_SAFE.encode(tampered);
        assert!(cipher.decrypt(&bad_token).is_err());
    }
}
