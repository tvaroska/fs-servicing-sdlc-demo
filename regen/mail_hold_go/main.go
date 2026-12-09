package main

import (
	"bytes"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

const (
	agentName         = "mail_hold"
	headerAgentKey    = "x-fs-agent-key"
	headerServiceKey  = "x-fs-service-key"
	headerIdentity    = "x-fs-identity"
	headerRequestID   = "x-fs-request-id"
	metaIdentity      = "fs.identity"
	metaRequestID     = "fs.request_id"
	metaConvID        = "fs.conversation_id"
	identityIssuer    = "springfield-web"
	audBank           = "springfield-bank"
	audAgents         = "springfield-agents"
	regenImplHeader   = "X-Regen-Impl"
	regenImplValue    = "go-stdlib-clean-room"
)

type keyMaterial struct {
	serviceKey       string
	agentKey         string
	allowedCallerSHA []string
	webIdentityPub   ed25519.PublicKey
}

type servicingPayload struct {
	Mode   string         `json:"mode"`
	Skill  string         `json:"skill"`
	Values map[string]any `json:"values"`
}

type serviceResult struct {
	Status   string         `json:"status"`
	Values   map[string]any `json:"values,omitempty"`
	Facts    map[string]any `json:"facts,omitempty"`
	Display  map[string]any `json:"display,omitempty"`
	Receipt  map[string]any `json:"receipt,omitempty"`
	Code     string         `json:"code,omitempty"`
	Errors   []string       `json:"errors,omitempty"`
	Question string         `json:"question,omitempty"`
}

type rpcRequest struct {
	JSONRPC string `json:"jsonrpc"`
	ID      any    `json:"id"`
	Method  string `json:"method"`
	Params  struct {
		Message struct {
			MessageID string `json:"messageId"`
			ContextID string `json:"contextId"`
			Role      string `json:"role"`
			Parts     []struct {
				Data map[string]any `json:"data"`
				Text string         `json:"text"`
			} `json:"parts"`
		} `json:"message"`
		Metadata map[string]any `json:"metadata"`
	} `json:"params"`
}

type identityClaims struct {
	Iss  string `json:"iss"`
	Aud  string `json:"aud"`
	Sub  string `json:"sub"`
	Role string `json:"role"`
	Sid  string `json:"sid"`
	Iat  int64  `json:"iat"`
	Exp  int64  `json:"exp"`
}

type server struct {
	secretsDir string
	coreURL    string
	recordsURL string
	agentURL   string
	httpClient *http.Client
	nowFunc    func() time.Time
}

func sha256Hex(raw string) string {
	sum := sha256.Sum256([]byte(raw))
	return hex.EncodeToString(sum[:])
}

func randomID(prefix string) string {
	b := make([]byte, 12)
	if _, err := rand.Read(b); err != nil {
		return fmt.Sprintf("%s_%d", prefix, time.Now().UnixNano())
	}
	return prefix + "_" + hex.EncodeToString(b)
}

func unquoteYAML(s string) string {
	s = strings.TrimSpace(s)
	if len(s) >= 2 && ((s[0] == '\'' && s[len(s)-1] == '\'') || (s[0] == '"' && s[len(s)-1] == '"')) {
		return s[1 : len(s)-1]
	}
	return s
}

func parseSimpleYAMLMap(path string, parentKey string) (map[string]string, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	out := map[string]string{}
	inParent := parentKey == ""
	parentIndent := -1
	for _, line := range strings.Split(string(raw), "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" || strings.HasPrefix(trimmed, "#") {
			continue
		}
		indent := len(line) - len(strings.TrimLeft(line, " "))
		if parentKey != "" {
			if !inParent {
				if trimmed == parentKey+":" {
					inParent = true
					parentIndent = indent
				}
				continue
			}
			if indent <= parentIndent {
				break
			}
		}
		parts := strings.SplitN(trimmed, ":", 2)
		if len(parts) != 2 {
			continue
		}
		k := unquoteYAML(parts[0])
		v := unquoteYAML(parts[1])
		if v != "" {
			out[k] = v
		}
	}
	return out, nil
}

func parseAgentKeysYAML(path string) (map[string]string, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	out := map[string]string{}
	inRoot := false
	currentAgent := ""
	for _, line := range strings.Split(string(raw), "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" || strings.HasPrefix(trimmed, "#") {
			continue
		}
		indent := len(line) - len(strings.TrimLeft(line, " "))
		if trimmed == "agent_keys:" && indent == 0 {
			inRoot = true
			continue
		}
		if !inRoot {
			continue
		}
		if indent == 0 {
			break
		}
		if indent == 2 && strings.HasSuffix(trimmed, ":") {
			currentAgent = unquoteYAML(strings.TrimSuffix(trimmed, ":"))
			continue
		}
		if indent == 4 && currentAgent != "" && strings.HasPrefix(trimmed, "key:") {
			parts := strings.SplitN(trimmed, ":", 2)
			if len(parts) == 2 {
				out[currentAgent] = unquoteYAML(parts[1])
			}
		}
	}
	return out, nil
}

func loadEd25519PublicKey(path string) (ed25519.PublicKey, error) {
	pemBytes, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	block, _ := pem.Decode(pemBytes)
	if block == nil {
		return nil, errors.New("invalid PEM block")
	}
	pub, err := x509.ParsePKIXPublicKey(block.Bytes)
	if err != nil {
		return nil, err
	}
	edPub, ok := pub.(ed25519.PublicKey)
	if !ok {
		return nil, errors.New("public key is not Ed25519")
	}
	return edPub, nil
}

func loadKeys(secretsDir string) (*keyMaterial, error) {
	km := &keyMaterial{}
	pub, err := loadEd25519PublicKey(filepath.Join(secretsDir, "web_identity.ed25519.pub"))
	if err != nil {
		return nil, fmt.Errorf("load web_identity.ed25519.pub: %w", err)
	}
	km.webIdentityPub = pub

	bundlePath := filepath.Join(secretsDir, "services", agentName+".yaml")
	if _, err := os.Stat(bundlePath); err == nil {
		if top, err := parseSimpleYAMLMap(bundlePath, ""); err == nil {
			km.serviceKey = top["service_key"]
		}
		if ak, err := parseSimpleYAMLMap(bundlePath, "agent_key"); err == nil {
			km.agentKey = ak["key"]
		}
		if hashes, err := parseSimpleYAMLMap(bundlePath, "allowed_caller_key_hashes"); err == nil {
			for _, h := range hashes {
				if h != "" {
					km.allowedCallerSHA = append(km.allowedCallerSHA, h)
				}
			}
		}
	}

	if km.serviceKey == "" {
		svcKeys, err := parseSimpleYAMLMap(filepath.Join(secretsDir, "service_keys.yaml"), "service_keys")
		if err != nil {
			return nil, fmt.Errorf("load service_keys.yaml: %w", err)
		}
		km.serviceKey = svcKeys[agentName]
	}

	if km.agentKey == "" || len(km.allowedCallerSHA) == 0 {
		agentKeys, err := parseAgentKeysYAML(filepath.Join(secretsDir, "agent_keys.yaml"))
		if err != nil {
			return nil, fmt.Errorf("load agent_keys.yaml: %w", err)
		}
		if km.agentKey == "" {
			km.agentKey = agentKeys[agentName]
		}
		if len(km.allowedCallerSHA) == 0 && agentKeys["orchestrator"] != "" {
			km.allowedCallerSHA = append(km.allowedCallerSHA, sha256Hex(agentKeys["orchestrator"]))
		}
	}

	if km.serviceKey == "" || km.agentKey == "" || len(km.allowedCallerSHA) == 0 {
		return nil, errors.New("incomplete key material for mail_hold")
	}
	return km, nil
}

func verifyEdDSAToken(token string, pub ed25519.PublicKey, now time.Time) (*identityClaims, error) {
	if strings.TrimSpace(token) == "" {
		return nil, errors.New("Identity token is missing")
	}
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return nil, errors.New("Malformed JWS token")
	}
	hdrBytes, err := base64.RawURLEncoding.DecodeString(parts[0])
	if err != nil {
		return nil, fmt.Errorf("Invalid JWS header encoding: %w", err)
	}
	var hdr struct {
		Alg string `json:"alg"`
	}
	if err := json.Unmarshal(hdrBytes, &hdr); err != nil || hdr.Alg != "EdDSA" {
		return nil, errors.New("Invalid JWS algorithm (expected EdDSA)")
	}
	sigBytes, err := base64.RawURLEncoding.DecodeString(parts[2])
	if err != nil {
		return nil, fmt.Errorf("Invalid JWS signature encoding: %w", err)
	}
	signingInput := []byte(parts[0] + "." + parts[1])
	if !ed25519.Verify(pub, signingInput, sigBytes) {
		return nil, errors.New("Invalid JWS signature")
	}
	payloadBytes, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return nil, fmt.Errorf("Invalid JWS payload encoding: %w", err)
	}
	var claims identityClaims
	if err := json.Unmarshal(payloadBytes, &claims); err != nil {
		return nil, fmt.Errorf("Invalid JWS claims: %w", err)
	}
	if claims.Iss != identityIssuer {
		return nil, fmt.Errorf("Invalid issuer %q", claims.Iss)
	}
	if claims.Aud != audBank && claims.Aud != audAgents {
		return nil, fmt.Errorf("Invalid audience %q", claims.Aud)
	}
	if claims.Role != "customer" {
		return nil, fmt.Errorf("Role %q is not permitted (expected ['customer'])", claims.Role)
	}
	if claims.Sub == "" || claims.Sid == "" || claims.Iat == 0 || claims.Exp == 0 {
		return nil, errors.New("Missing required identity claims")
	}
	if now.Unix() >= claims.Exp {
		return nil, errors.New("Identity token expired")
	}
	return &claims, nil
}

func resolveMailHoldDates(values map[string]any, today time.Time) (string, string, int, *serviceResult) {
	todayDate := time.Date(today.Year(), today.Month(), today.Day(), 0, 0, 0, 0, time.UTC)

	rawStart, ok := values["start_date"].(string)
	if !ok || strings.TrimSpace(rawStart) == "" {
		return "", "", 0, &serviceResult{
			Status: "refused",
			Code:   "missing_start_date",
			Errors: []string{"start_date (YYYY-MM-DD) is required"},
		}
	}
	startDt, err := time.Parse("2006-01-02", strings.TrimSpace(rawStart))
	if err != nil {
		return "", "", 0, &serviceResult{
			Status: "refused",
			Code:   "invalid_date",
			Errors: []string{fmt.Sprintf("start_date must be a valid ISO-8601 date (YYYY-MM-DD), got %q", rawStart)},
		}
	}

	var endDt time.Time
	rawEnd, endIsStr := values["end_date"].(string)
	if endIsStr && strings.TrimSpace(rawEnd) != "" {
		parsedEnd, err := time.Parse("2006-01-02", strings.TrimSpace(rawEnd))
		if err != nil {
			return "", "", 0, &serviceResult{
				Status: "refused",
				Code:   "invalid_date",
				Errors: []string{fmt.Sprintf("end_date must be a valid ISO-8601 date (YYYY-MM-DD), got %q", rawEnd)},
			}
		}
		endDt = parsedEnd
	} else if rawDays, hasDays := values["days"]; hasDays && rawDays != nil {
		if _, isBool := rawDays.(bool); isBool {
			return "", "", 0, &serviceResult{
				Status: "refused",
				Code:   "missing_end_date",
				Errors: []string{"end_date (YYYY-MM-DD) is required"},
			}
		}
		var daysInt int
		switch v := rawDays.(type) {
		case float64:
			if v != float64(int(v)) {
				return "", "", 0, &serviceResult{
					Status: "refused",
					Code:   "invalid_hold_duration",
					Errors: []string{"days must be an integer between 1 and 90"},
				}
			}
			daysInt = int(v)
		case int:
			daysInt = v
		case string:
			parsed, err := strconv.Atoi(strings.TrimSpace(v))
			if err != nil {
				return "", "", 0, &serviceResult{
					Status: "refused",
					Code:   "invalid_hold_duration",
					Errors: []string{"days must be an integer between 1 and 90"},
				}
			}
			daysInt = parsed
		default:
			return "", "", 0, &serviceResult{
				Status: "refused",
				Code:   "invalid_hold_duration",
				Errors: []string{"days must be an integer between 1 and 90"},
			}
		}
		endDt = startDt.AddDate(0, 0, daysInt)
	} else {
		return "", "", 0, &serviceResult{
			Status: "refused",
			Code:   "missing_end_date",
			Errors: []string{"end_date (YYYY-MM-DD) is required"},
		}
	}

	days := int(endDt.Sub(startDt).Hours() / 24)
	if days < 1 {
		return "", "", 0, &serviceResult{
			Status: "refused",
			Code:   "invalid_hold_duration",
			Errors: []string{"Mail hold end_date must be at least 1 day after start_date"},
		}
	}
	if startDt.Before(todayDate) {
		return "", "", 0, &serviceResult{
			Status: "refused",
			Code:   "past_start_date",
			Errors: []string{fmt.Sprintf("Mail hold start_date (%s) cannot be in the past (today is %s)", startDt.Format("2006-01-02"), todayDate.Format("2006-01-02"))},
		}
	}
	if days > 90 {
		return "", "", 0, &serviceResult{
			Status: "refused",
			Code:   "hold_exceeds_max_days",
			Errors: []string{fmt.Sprintf("Mail hold duration (%d days) cannot exceed 90 days", days)},
		}
	}
	return startDt.Format("2006-01-02"), endDt.Format("2006-01-02"), days, nil
}

func (s *server) buildAgentCard() map[string]any {
	return map[string]any{
		"name":        agentName,
		"description": "Place a temporary mail hold on a customer's physical mail for 1 to 90 days.",
		"version":     "2.0.0",
		"default_input_modes":  []string{"application/json", "text/plain"},
		"default_output_modes": []string{"application/json", "text/plain"},
		"supported_interfaces": []map[string]any{
			{
				"protocol_binding": "JSONRPC",
				"protocol_version": "1.0",
				"url":              s.agentURL,
			},
		},
		"skills": []map[string]any{
			{
				"id":          "mail_hold",
				"name":        "Mail Hold",
				"description": "Place a temporary mail hold for 1 to 90 days",
				"tags":        []string{"mail", "hold", "servicing"},
			},
		},
		"capabilities": map[string]any{
			"streaming":          false,
			"push_notifications": false,
			"extensions": []map[string]any{
				{
					"uri":         "https://github.com/tvaroska/fs-servicing/ext/servicing/v1",
					"description": "Springfield Savings governed servicing extension v1",
					"required":    true,
					"params": map[string]any{
						"display_name": "Mail Hold Specialist",
						"owner":        "Springfield Operations",
						"risk_tier":    "low",
						"skills": map[string]any{
							"mail_hold": map[string]any{
								"modes":      []string{"prepare", "execute"},
								"data_scope": []string{"start_date", "end_date"},
								"input_schema": map[string]any{
									"type":     "object",
									"required": []string{"start_date", "end_date"},
									"properties": map[string]any{
										"start_date": map[string]any{
											"type":        "string",
											"description": "Start date of the mail hold in YYYY-MM-DD format",
										},
										"end_date": map[string]any{
											"type":        "string",
											"description": "End date of the mail hold in YYYY-MM-DD format (1 to 90 days after start_date)",
										},
									},
								},
							},
						},
					},
				},
			},
		},
	}
}

func (s *server) callCoreMailHold(km *keyMaterial, customerID, startDate, endDate, identityToken, requestID string) (map[string]any, string, string, error) {
	bodyBytes, _ := json.Marshal(map[string]string{
		"start_date": startDate,
		"end_date":   endDate,
	})
	url := strings.TrimRight(s.coreURL, "/") + "/customers/" + customerID + "/mail-hold"
	req, err := http.NewRequest(http.MethodPost, url, bytes.NewReader(bodyBytes))
	if err != nil {
		return nil, "core_request_error", err.Error(), err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set(headerAgentKey, km.agentKey)
	req.Header.Set(headerIdentity, identityToken)
	req.Header.Set(headerRequestID, requestID)

	resp, err := s.httpClient.Do(req)
	if err != nil {
		return nil, "core_unreachable", err.Error(), err
	}
	defer resp.Body.Close()
	respBytes, _ := io.ReadAll(resp.Body)
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		code := "core_mail_hold_refused"
		msg := string(respBytes)
		var parsed map[string]any
		if json.Unmarshal(respBytes, &parsed) == nil {
			if c, ok := parsed["code"].(string); ok && c != "" {
				code = c
			}
			if d, ok := parsed["detail"].(string); ok && d != "" {
				msg = d
			} else if dMap, ok := parsed["detail"].(map[string]any); ok {
				if c, ok := dMap["code"].(string); ok && c != "" {
					code = c
				}
				if m, ok := dMap["message"].(string); ok && m != "" {
					msg = m
				}
			}
		}
		return nil, code, msg, errors.New(msg)
	}
	var receipt map[string]any
	if err := json.Unmarshal(respBytes, &receipt); err != nil {
		return nil, "core_invalid_json", err.Error(), err
	}
	return receipt, "", "", nil
}

func (s *server) logInbound(km *keyMaterial, requestID, conversationID, taskID, mode, skill, status string) error {
	bodyBytes, _ := json.Marshal(map[string]string{
		"request_id":      requestID,
		"conversation_id": conversationID,
		"agent":           agentName,
		"task_id":         taskID,
		"mode":            mode,
		"skill":           skill,
		"status":          status,
	})
	url := strings.TrimRight(s.recordsURL, "/") + "/agent-inbound"
	req, err := http.NewRequest(http.MethodPost, url, bytes.NewReader(bodyBytes))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set(headerServiceKey, km.serviceKey)

	resp, err := s.httpClient.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		b, _ := io.ReadAll(resp.Body)
		return fmt.Errorf("records HTTP %d: %s", resp.StatusCode, string(b))
	}
	return nil
}

func writeJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set(regenImplHeader, regenImplValue)
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

func (s *server) authenticateCaller(r *http.Request, km *keyMaterial) (int, map[string]string) {
	provided := strings.TrimSpace(r.Header.Get(headerAgentKey))
	if provided == "" {
		return http.StatusUnauthorized, map[string]string{
			"code":   "missing_caller_key",
			"detail": "Missing " + headerAgentKey + " header",
		}
	}
	providedHash := sha256Hex(provided)
	for _, expected := range km.allowedCallerSHA {
		if subtle.ConstantTimeCompare([]byte(providedHash), []byte(expected)) == 1 {
			return 0, nil
		}
	}
	return http.StatusForbidden, map[string]string{
		"code":   "invalid_caller_key",
		"detail": "Unauthorized A2A caller for " + agentName,
	}
}

func (s *server) handleRPC(w http.ResponseWriter, r *http.Request) {
	km, err := loadKeys(s.secretsDir)
	if err != nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{
			"code":   "caller_auth_misconfigured",
			"detail": err.Error(),
		})
		return
	}
	if status, errBody := s.authenticateCaller(r, km); status != 0 {
		writeJSON(w, status, errBody)
		return
	}

	var req rpcRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusOK, map[string]any{
			"jsonrpc": "2.0",
			"id":      nil,
			"error":   map[string]any{"code": -32700, "message": "Invalid JSON: " + err.Error()},
		})
		return
	}
	if req.Method != "SendMessage" {
		writeJSON(w, http.StatusOK, map[string]any{
			"jsonrpc": "2.0",
			"id":      req.ID,
			"error":   map[string]any{"code": -32601, "message": "Method not found: " + req.Method},
		})
		return
	}

	taskID := randomID("task")
	ctxID := req.Params.Message.ContextID
	if ctxID == "" {
		ctxID = "ctx-default"
	}
	meta := req.Params.Metadata
	requestID, _ := meta[metaRequestID].(string)
	if requestID == "" {
		requestID = "req_unknown"
	}
	convID, _ := meta[metaConvID].(string)
	if convID == "" {
		convID = ctxID
	}
	identityToken, _ := meta[metaIdentity].(string)

	var rawData map[string]any
	for _, part := range req.Params.Message.Parts {
		if part.Data != nil {
			rawData = part.Data
			break
		}
	}
	payload := servicingPayload{Mode: "prepare", Skill: agentName, Values: map[string]any{}}
	if rawData != nil {
		b, _ := json.Marshal(rawData)
		_ = json.Unmarshal(b, &payload)
		if payload.Values == nil {
			payload.Values = map[string]any{}
		}
	}

	var result serviceResult
	startDate, endDate, days, errRes := resolveMailHoldDates(payload.Values, s.nowFunc())
	if errRes != nil {
		result = *errRes
	} else {
		canonicalValues := map[string]any{"start_date": startDate, "end_date": endDate}
		if payload.Mode == "prepare" {
			result = serviceResult{
				Status: "ready",
				Values: canonicalValues,
				Facts:  map[string]any{"days": days},
				Display: map[string]any{
					"action":     "Place temporary mail hold",
					"start_date": startDate,
					"end_date":   endDate,
					"days":       days,
				},
			}
		} else {
			claims, verr := verifyEdDSAToken(identityToken, km.webIdentityPub, s.nowFunc())
			if verr != nil {
				result = serviceResult{
					Status: "refused",
					Code:   "invalid_identity_token",
					Errors: []string{verr.Error()},
				}
			} else {
				receipt, code, msg, cerr := s.callCoreMailHold(km, claims.Sub, startDate, endDate, identityToken, requestID)
				if cerr != nil {
					result = serviceResult{
						Status: "refused",
						Code:   code,
						Errors: []string{msg},
					}
				} else {
					result = serviceResult{
						Status:  "completed",
						Values:  canonicalValues,
						Facts:   map[string]any{"days": days},
						Receipt: receipt,
						Display: map[string]any{
							"start_date": startDate,
							"end_date":   endDate,
							"days":       days,
						},
					}
				}
			}
		}
	}

	if err := s.logInbound(km, requestID, convID, taskID, payload.Mode, payload.Skill, result.Status); err != nil {
		writeJSON(w, http.StatusOK, map[string]any{
			"jsonrpc": "2.0",
			"id":      req.ID,
			"result": map[string]any{
				"task": map[string]any{
					"id":        taskID,
					"contextId": ctxID,
					"status": map[string]any{
						"state": "TASK_STATE_FAILED",
						"message": map[string]any{
							"role":  "ROLE_AGENT",
							"parts": []map[string]any{{"text": "Audit log failure: " + err.Error()}},
						},
					},
				},
			},
		})
		return
	}

	summary := result.Status
	if len(result.Errors) > 0 {
		summary = result.Errors[0]
	}
	resBytes, _ := json.Marshal(result)
	var resMap map[string]any
	_ = json.Unmarshal(resBytes, &resMap)

	writeJSON(w, http.StatusOK, map[string]any{
		"jsonrpc": "2.0",
		"id":      req.ID,
		"result": map[string]any{
			"task": map[string]any{
				"id":        taskID,
				"contextId": ctxID,
				"status": map[string]any{
					"state": "TASK_STATE_COMPLETED",
					"message": map[string]any{
						"role":  "ROLE_AGENT",
						"parts": []map[string]any{{"text": summary}},
					},
				},
				"artifacts": []map[string]any{
					{
						"artifactId": "artifact-service-result",
						"name":       "service_result",
						"parts":      []map[string]any{{"data": resMap}},
					},
				},
			},
		},
	})
}

func (s *server) routes() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]string{"status": "healthy", "agent": agentName})
	})
	cardHandler := func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, s.buildAgentCard())
	}
	mux.HandleFunc("/.well-known/agent-card.json", cardHandler)
	mux.HandleFunc("/.well-known/agent.json", cardHandler)
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/" {
			http.NotFound(w, r)
			return
		}
		s.handleRPC(w, r)
	})
	return mux
}

func envOr(key, fallback string) string {
	if v := strings.TrimSpace(os.Getenv(key)); v != "" {
		return v
	}
	return fallback
}

func main() {
	port := envOr("PORT", "8202")
	srv := &server{
		secretsDir: envOr("FS_SECRETS_DIR", "secrets"),
		coreURL:    envOr("FS_CORE_URL", "http://localhost:8020"),
		recordsURL: envOr("FS_RECORDS_URL", "http://localhost:8010"),
		agentURL:   envOr("AGENT_URL", "http://localhost:"+port),
		httpClient: &http.Client{Timeout: 15 * time.Second},
		nowFunc:    time.Now,
	}
	addr := "0.0.0.0:" + port
	log.Printf("mail_hold (go-stdlib-clean-room) listening on %s", addr)
	if err := http.ListenAndServe(addr, srv.routes()); err != nil {
		log.Fatal(err)
	}
}
