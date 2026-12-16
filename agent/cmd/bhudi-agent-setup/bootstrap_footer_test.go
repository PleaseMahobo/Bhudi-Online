package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"strings"
	"testing"
)

func customerPackage(payload bootstrap) []byte {
	encoded, _ := json.Marshal(payload)
	length := make([]byte, 8)
	binary.LittleEndian.PutUint64(length, uint64(len(encoded)))
	out := append([]byte("MZ-test-installer-base"), encoded...)
	out = append(out, length...)
	return append(out, []byte(magic)...)
}

func TestReadBootstrapFromPortalFooter(t *testing.T) {
	want := bootstrap{
		ServerURL:       "https://bhudi-online-production.up.railway.app",
		EnrollmentToken: strings.Repeat("t", 48),
		TenantID:        "8f4c5d66-9b37-4c31-bb82-4c21a2e0f6f1",
	}
	pkg := customerPackage(want)
	got, err := readBootstrapFrom(bytes.NewReader(pkg), int64(len(pkg)))
	if err != nil {
		t.Fatalf("portal-generated customer package rejected: %v", err)
	}
	if got != want {
		t.Fatalf("bootstrap mismatch: got %#v want %#v", got, want)
	}
}

func TestReadBootstrapFromRejectsGenericBase(t *testing.T) {
	base := []byte("MZ-generic-installer-without-customer-footer")
	if _, err := readBootstrapFrom(bytes.NewReader(base), int64(len(base))); err == nil {
		t.Fatal("generic base installer was accepted as customer-specific")
	}
}

func TestReadBootstrapFromRejectsMissingTenantBinding(t *testing.T) {
	pkg := customerPackage(bootstrap{
		ServerURL:       "https://bhudi-online-production.up.railway.app",
		EnrollmentToken: strings.Repeat("t", 48),
	})
	if _, err := readBootstrapFrom(bytes.NewReader(pkg), int64(len(pkg))); err == nil {
		t.Fatal("bootstrap without tenant ID was accepted")
	}
}

func TestReadBootstrapFromRejectsCorruptFooter(t *testing.T) {
	pkg := customerPackage(bootstrap{
		ServerURL:       "https://bhudi-online-production.up.railway.app",
		EnrollmentToken: strings.Repeat("t", 48),
		TenantID:        "tenant-1",
	})
	pkg[len(pkg)-1] ^= 0xff
	if _, err := readBootstrapFrom(bytes.NewReader(pkg), int64(len(pkg))); err == nil {
		t.Fatal("corrupt bootstrap footer was accepted")
	}
}
