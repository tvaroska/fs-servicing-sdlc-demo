package main

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"testing"
	"time"
)

func TestResolveMailHoldDates(t *testing.T) {
	today := time.Date(2026, 12, 9, 10, 0, 0, 0, time.UTC)

	start, end, days, errRes := resolveMailHoldDates(map[string]any{
		"start_date": "2026-12-15",
		"end_date":   "2027-01-14",
	}, today)
	if errRes != nil || start != "2026-12-15" || end != "2027-01-14" || days != 30 {
		t.Fatalf("expected valid 30d hold, got %s %s %d %+v", start, end, days, errRes)
	}

	_, _, _, errRes = resolveMailHoldDates(map[string]any{
		"start_date": "2026-12-01",
		"end_date":   "2026-12-10",
	}, today)
	if errRes == nil || errRes.Code != "past_start_date" {
		t.Fatalf("expected past_start_date, got %+v", errRes)
	}

	_, _, _, errRes = resolveMailHoldDates(map[string]any{
		"start_date": "2026-12-15",
		"end_date":   "2027-04-01",
	}, today)
	if errRes == nil || errRes.Code != "hold_exceeds_max_days" {
		t.Fatalf("expected hold_exceeds_max_days, got %+v", errRes)
	}

	_, _, days, errRes = resolveMailHoldDates(map[string]any{
		"start_date": "2026-12-15",
		"days":       float64(14),
	}, today)
	if errRes != nil || days != 14 {
		t.Fatalf("expected 14d from days field, got %d %+v", days, errRes)
	}
}

func TestVerifyEdDSAToken(t *testing.T) {
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Date(2026, 12, 9, 12, 0, 0, 0, time.UTC)
	hdr := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"EdDSA","typ":"JWT"}`))
	claimsBytes, _ := json.Marshal(identityClaims{
		Iss:  identityIssuer,
		Aud:  audBank,
		Sub:  "CUST001",
		Role: "customer",
		Sid:  "sid_123",
		Iat:  now.Unix() - 10,
		Exp:  now.Unix() + 600,
	})
	payload := base64.RawURLEncoding.EncodeToString(claimsBytes)
	sig := base64.RawURLEncoding.EncodeToString(ed25519.Sign(priv, []byte(hdr+"."+payload)))
	token := hdr + "." + payload + "." + sig

	got, err := verifyEdDSAToken(token, pub, now)
	if err != nil || got.Sub != "CUST001" {
		t.Fatalf("expected CUST001, got %+v err=%v", got, err)
	}

	if _, err := verifyEdDSAToken(token, pub, now.Add(time.Hour)); err == nil {
		t.Fatal("expected expired token error")
	}
}
