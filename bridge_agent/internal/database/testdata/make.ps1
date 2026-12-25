# Makes shop.mdb, and locked.mdb behind a password, with the 32-bit driver every Windows has:
#   C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe -ExecutionPolicy Bypass -File make.ps1
# Everything in them is made up. odbc_windows_test.go says what each table is for.
$ErrorActionPreference = 'Stop'
$driver = 'Microsoft Access Driver (*.mdb)'
Add-Type -Namespace Dcs -Name Odbc -MemberDefinition @'
[DllImport("odbccp32.dll", CharSet = CharSet.Unicode)]
public static extern bool SQLConfigDataSourceW(IntPtr parent, ushort request, string driver, string attributes);
'@
$shop = Join-Path $PSScriptRoot 'shop.mdb'
$locked = Join-Path $PSScriptRoot 'locked.mdb'
Remove-Item $shop, $locked -ErrorAction SilentlyContinue
foreach ($file in $shop, $locked) {
    if (-not [Dcs.Odbc]::SQLConfigDataSourceW([IntPtr]::Zero, 1, $driver, "CREATE_DBV4=`"$file`" General`0`0")) { throw 'no database' }
}

function Invoke-Sql([string] $file, [string[]] $statements) {
    $c = New-Object System.Data.Odbc.OdbcConnection("Driver={$driver};DBQ=$file;ExtendedAnsiSQL=1;")
    $c.Open()
    try {
        $all = $c.BeginTransaction()
        foreach ($s in $statements) {
            $k = $c.CreateCommand(); $k.Transaction = $all; $k.CommandText = $s
            try { [void]$k.ExecuteNonQuery() } catch { throw "$s : $($_.Exception.Message)" } finally { $k.Dispose() }
        }
        $all.Commit()
    } finally { $c.Close() }
}

Invoke-Sql $shop @(
    'CREATE TABLE Parties (PartyID COUNTER CONSTRAINT PrimaryKey PRIMARY KEY, [Party Name] VARCHAR(60) NOT NULL, GSTIN VARCHAR(15), ChangedOn DATETIME)'
    'CREATE UNIQUE INDEX GstinOnce ON Parties (GSTIN)'
    'CREATE INDEX ByName ON Parties ([Party Name])'
    "INSERT INTO Parties ([Party Name], GSTIN, ChangedOn) VALUES ('Asha Traders', '27AAAPA1234A1Z5', #2024-01-05 10:20:30#)"
    "INSERT INTO Parties ([Party Name], ChangedOn) VALUES ('Ravi Stores', #2024-02-05#)"
    "INSERT INTO Parties ([Party Name], GSTIN, ChangedOn) VALUES ('Sita & Co', '24AAACS4321C1Z9', #2024-03-01 09:00:00#)"
    # a key a program has named: the driver says neither that it is one nor that its columns are never empty
    'CREATE TABLE Bills (BillNo VARCHAR(12) NOT NULL, FY INTEGER NOT NULL, PartyID INTEGER, Total CURRENCY, Rate DECIMAL(6,3), BillDate DATETIME, Paid BIT, CONSTRAINT BillKey PRIMARY KEY (FY, BillNo), CONSTRAINT BillParty FOREIGN KEY (PartyID) REFERENCES Parties (PartyID))'
    # a unique index in which a row lacks a value is no key
    'CREATE TABLE Loose (Code VARCHAR(5), Qty INTEGER)'
    'CREATE UNIQUE INDEX CodeOnce ON Loose (Code)'
    "INSERT INTO Loose VALUES ('A', 1)"
    'INSERT INTO Loose VALUES (NULL, 2)'
    'CREATE TABLE Nothing (ID INTEGER CONSTRAINT PrimaryKey PRIMARY KEY, [Note] VARCHAR(10))'
)
$bills = foreach ($n in 1..1200) {
    $fy = 2023 + ($n % 2)
    $day = [datetime]::new(2023, 4, 1).AddHours($n)
    "INSERT INTO Bills VALUES ('INV-{0:d5}', {1}, {2}, {3}.0625, 18.125, #{4}#, {5})" -f $n, $fy, (1 + $n % 3), $n,
        $day.ToString('yyyy-MM-dd HH:mm:ss', [cultureinfo]::InvariantCulture), ($n % 2)
}
Invoke-Sql $shop $bills
Invoke-Sql $shop @('CREATE VIEW BillsByParty AS SELECT PartyID, COUNT(*) AS Bills, SUM(Total) AS Owed FROM Bills GROUP BY PartyID')
Invoke-Sql $locked @('CREATE TABLE Secrets (ID INTEGER CONSTRAINT PrimaryKey PRIMARY KEY)', 'INSERT INTO Secrets VALUES (7)')
$c = New-Object System.Data.Odbc.OdbcConnection("Driver={$driver};DBQ=$locked;Exclusive=1;ExtendedAnsiSQL=1;")
$c.Open()
$k = $c.CreateCommand(); $k.CommandText = 'ALTER DATABASE PASSWORD [a}b c] NULL'; [void]$k.ExecuteNonQuery()
$c.Close()
Get-ChildItem $shop, $locked | Select-Object Name, Length
