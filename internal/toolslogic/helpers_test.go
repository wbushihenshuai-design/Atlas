package toolslogic

import (
	"errors"
	"reflect"
	"testing"
)

func asToolError(t *testing.T, err error) *Error {
	t.Helper()
	var te *Error
	if !errors.As(err, &te) {
		t.Fatalf("expected *toolslogic.Error, got %T: %v", err, err)
	}
	return te
}

func checkError(t *testing.T, name string, err error, code, message string, retryable bool, effectOutcome string, details map[string]any) {
	t.Helper()
	te := asToolError(t, err)
	if te.Code != code || te.Message != message || te.Retryable != retryable || te.EffectOutcome != effectOutcome {
		t.Errorf("%s error = {code:%s message:%q retryable:%v outcome:%s}; Python-verified {code:%s message:%q retryable:%v outcome:%s}",
			name, te.Code, te.Message, te.Retryable, te.EffectOutcome, code, message, retryable, effectOutcome)
	}
	if len(details) == 0 {
		if len(te.Details) != 0 {
			t.Errorf("%s details = %v; Python-verified empty", name, te.Details)
		}
	} else if !reflect.DeepEqual(te.Details, details) {
		t.Errorf("%s details = %v; Python-verified %v", name, te.Details, details)
	}
}
