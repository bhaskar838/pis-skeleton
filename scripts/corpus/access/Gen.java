import com.healthmarketscience.jackcess.ColumnBuilder;
import com.healthmarketscience.jackcess.DataType;
import com.healthmarketscience.jackcess.Database;
import com.healthmarketscience.jackcess.DatabaseBuilder;
import com.healthmarketscience.jackcess.DateTimeType;
import com.healthmarketscience.jackcess.Table;
import com.healthmarketscience.jackcess.TableBuilder;
import java.io.File;
import java.math.BigDecimal;
import java.time.LocalDateTime;

/**
 * Writes the MS Access fixtures of the parse-worker corpus (P1-T6a): the same tables as Jet 4 (.mdb, Access
 * 2000-2003) and ACE (.accdb, Access 2010+). Run by build.sh in a JVM container; the output is deterministic
 * apart from the files' own timestamps, and every value is made up.
 */
public class Gen {
    public static void main(String[] args) throws Exception {
        File out = new File(args[0]);
        write(new File(out, "billing.mdb"), Database.FileFormat.V2000);
        write(new File(out, "billing.accdb"), Database.FileFormat.V2010);
        writeEmpty(new File(out, "no_tables.mdb"));
    }

    static Database create(File file, Database.FileFormat format) throws Exception {
        file.delete();
        Database db = new DatabaseBuilder(file).setFileFormat(format).create();
        db.setDateTimeType(DateTimeType.LOCAL_DATE_TIME);
        return db;
    }

    static void write(File file, Database.FileFormat format) throws Exception {
        try (Database db = create(file, format)) {
            Table customers = new TableBuilder("Customers")
                .addColumn(new ColumnBuilder("ID", DataType.LONG).setAutoNumber(true))
                .addColumn(new ColumnBuilder("Name", DataType.TEXT).setLengthInUnits(100))
                .addColumn(new ColumnBuilder("Notes", DataType.MEMO))
                .addColumn(new ColumnBuilder("Active", DataType.BOOLEAN))
                .addColumn(new ColumnBuilder("Balance", DataType.MONEY))
                .addColumn(new ColumnBuilder("Rate", DataType.DOUBLE))
                .addColumn(new ColumnBuilder("Ratio", DataType.FLOAT))
                .addColumn(new ColumnBuilder("Since", DataType.SHORT_DATE_TIME))
                .addColumn(new ColumnBuilder("Photo", DataType.OLE))
                .addColumn(new ColumnBuilder("Code", DataType.GUID))
                .addColumn(new ColumnBuilder("Qty", DataType.INT))
                .addColumn(new ColumnBuilder("Grade", DataType.BYTE))
                .addColumn(new ColumnBuilder("Amount", DataType.NUMERIC).setPrecision(18).setScale(4))
                .addColumn(new ColumnBuilder("Tag", DataType.BINARY).setLength(4))
                .toTable(db);
            customers.addRow(null, "Asha Traders", "First line\nsecond line", true, new BigDecimal("1234.5600"),
                0.1, 1.5f, LocalDateTime.of(2024, 1, 5, 0, 0), new byte[] {0, 1, 2, (byte) 255},
                "{6F9619FF-8B86-D011-B42D-00C04FC964FF}", (short) 7, (byte) 3, new BigDecimal("12.3400"),
                new byte[] {(byte) 0xde, (byte) 0xad, (byte) 0xbe, (byte) 0xef});
            customers.addRow(null, "", "", false, new BigDecimal("-0.0100"), 1e20, -2.25f,
                LocalDateTime.of(1899, 12, 30, 13, 45, 10), null, null, (short) -32768, (byte) 255,
                new BigDecimal("-99999999999999.9999"), null);
            customers.addRow(null, null, null, false, null, null, null, null, null, null, null, null, null, null);
            customers.addRow(null, "Ravi \"RK\" Kumar, Pune", "tab\there, back\\slash\r\nCRLF", true,
                new BigDecimal("922337203685477.5807"), -0.5, 0f, LocalDateTime.of(2031, 12, 31, 23, 59, 59),
                new byte[0], "{00000000-0000-0000-0000-000000000001}", (short) 32767, (byte) 0,
                new BigDecimal("0.0001"), new byte[] {0, 0, 0, 0});
            customers.addRow(null, "राम ट्रेडर्स", "बही खाता", true, new BigDecimal("100000.0000"), 2.5, 3f,
                LocalDateTime.of(2023, 4, 1, 9, 30, 0), null, null, (short) 1, (byte) 1, null, null);

            Table lines = new TableBuilder("Invoice Lines")
                .addColumn(new ColumnBuilder("Invoice", DataType.TEXT).setLengthInUnits(12))
                .addColumn(new ColumnBuilder("Line", DataType.LONG))
                .addColumn(new ColumnBuilder("Item", DataType.TEXT).setLengthInUnits(40))
                .addColumn(new ColumnBuilder("Amount", DataType.MONEY))
                .toTable(db);
            for (int i = 1; i <= 120; i++) {
                lines.addRow(String.format("INV-%05d", (i + 2) / 3), i, "Item " + (i % 17),
                    new BigDecimal(i * 37 % 10000).movePointLeft(2));
            }

            new TableBuilder("Empty")
                .addColumn(new ColumnBuilder("A", DataType.TEXT))
                .addColumn(new ColumnBuilder("B", DataType.LONG))
                .toTable(db);

            Table party = new TableBuilder("पार्टी खाता")
                .addColumn(new ColumnBuilder("नाम", DataType.TEXT))
                .addColumn(new ColumnBuilder("शेष", DataType.MONEY))
                .toTable(db);
            party.addRow("सीता", new BigDecimal("5.0000"));
        }
    }

    static void writeEmpty(File file) throws Exception {
        try (Database db = create(file, Database.FileFormat.V2000)) {
            // no user tables at all
        }
    }
}
