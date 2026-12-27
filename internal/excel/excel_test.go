package excel

import (
	"bytes"
	"testing"

	"github.com/xuri/excelize/v2"
)

func TestSafeCellValueAndMonthlyBillWorkbook(t *testing.T) {
	if got := SafeCellValue(`=cmd|"/c calc"!A0`); got != `'=cmd|"/c calc"!A0` {
		t.Fatalf("formula escape got %v", got)
	}
	if got := SafeCellValue("+1+1"); got != "'+1+1" {
		t.Fatalf("plus escape got %v", got)
	}
	if got := SafeCellValue(-95.0); got != -95.0 {
		t.Fatalf("negative float mutated: %v", got)
	}
	if got := SafeCellValue("张三"); got != "张三" {
		t.Fatalf("normal string mutated: %v", got)
	}

	f, err := BuildMonthlyBills("2026-09", []MonthlyBillSummary{
		{
			StudentNo: "S00001", StudentName: "乙班学生", CoursesDisplay: "B课程",
			BillableCount: 1, TotalCents: 9500,
			Items: []MonthlyBillItem{{Date: "2026-09-10", CourseName: "B课程", SessionNumber: 1, EnrolledCount: 1, UnitCents: 9500, StatusLabel: "已签到", AmountCents: 9500}},
		},
	}, 9500)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	var buf bytes.Buffer
	if err := f.Write(&buf); err != nil {
		t.Fatal(err)
	}
	rd, err := excelize.OpenReader(&buf)
	if err != nil {
		t.Fatal(err)
	}
	defer rd.Close()
	name, _ := rd.GetCellValue("月度学生账单汇总", "C2")
	amt, _ := rd.GetCellValue("月度学生账单汇总", "I2")
	if name != "乙班学生" || amt != "95.00" && amt != "95" {
		t.Fatalf("unexpected cells: name=%q amt=%q", name, amt)
	}
}
