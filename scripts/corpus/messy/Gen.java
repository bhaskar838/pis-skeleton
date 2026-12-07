import com.healthmarketscience.jackcess.ColumnBuilder;
import com.healthmarketscience.jackcess.DataType;
import com.healthmarketscience.jackcess.Database;
import com.healthmarketscience.jackcess.DatabaseBuilder;
import com.healthmarketscience.jackcess.DateTimeType;
import com.healthmarketscience.jackcess.Table;
import com.healthmarketscience.jackcess.TableBuilder;
import java.io.File;
import java.math.BigDecimal;
import java.math.RoundingMode;
import java.time.LocalDateTime;
import java.util.Random;

/**
 * Writes Arjun Traders' old MS Access billing database for the Messy Data Corpus (P1-T13b, SPEC §14.5): parties
 * with Hindi names and Dr/Cr opening balances, bills and bill items, 2016-2019, as Jet 4 (.mdb, Access 2000-2003).
 * Run by build.sh in a JVM container. The content is fixed by the seed; the file's own timestamps are not.
 * Every name and amount is made up.
 */
public class Gen {
    static final String[] PARTIES = {
        "शर्मा ट्रेडर्स", "गुप्ता एंड संस", "जैन किराना स्टोर", "अग्रवाल एंटरप्राइजेज", "पटेल ब्रदर्स",
        "Sharma Traders", "Verma & Sons", "Maheshwari Kirana", "Soni Brothers", "Rathore Agencies",
    };
    static final String[] TOWNS = {"Indore", "Dewas", "Ujjain", "Mhow"};
    static final String[] ITEMS = {"Basmati Rice 1121", "Toor Dal", "Sugar M-30", "Wheat Lokwan", "Chana Dal"};
    static final String[] UNITS = {"KG", "QTL", "BAG"};

    public static void main(String[] args) throws Exception {
        File file = new File(args[0], "billing_2016.mdb");
        file.delete();
        Random rng = new Random(2016);
        try (Database db = new DatabaseBuilder(file).setFileFormat(Database.FileFormat.V2000).create()) {
            db.setDateTimeType(DateTimeType.LOCAL_DATE_TIME);
            Table parties = new TableBuilder("Parties")
                .addColumn(new ColumnBuilder("PartyID", DataType.LONG).setAutoNumber(true))
                .addColumn(new ColumnBuilder("PartyName", DataType.TEXT).setLengthInUnits(100))
                .addColumn(new ColumnBuilder("Town", DataType.TEXT).setLengthInUnits(50))
                .addColumn(new ColumnBuilder("Phone", DataType.TEXT).setLengthInUnits(20))
                .addColumn(new ColumnBuilder("OpeningBalance", DataType.MONEY))
                .addColumn(new ColumnBuilder("DrCr", DataType.TEXT).setLengthInUnits(2))
                .addColumn(new ColumnBuilder("Notes", DataType.MEMO))
                .toTable(db);
            for (int i = 0; i < PARTIES.length; i++) {
                String notes = i % 3 == 0 ? "उधार सीमा 2 लाख\r\nपुराना हिसाब 2015 में साफ" : (i % 3 == 1 ? "" : null);
                parties.addRow(null, PARTIES[i], TOWNS[i % TOWNS.length], "0731-" + (2400000 + rng.nextInt(99999)),
                    money(rng, 2_000_000), rng.nextBoolean() ? "Dr" : "Cr", notes);
            }
            Table bills = new TableBuilder("Bills")
                .addColumn(new ColumnBuilder("BillNo", DataType.LONG))
                .addColumn(new ColumnBuilder("BillDate", DataType.SHORT_DATE_TIME))
                .addColumn(new ColumnBuilder("PartyID", DataType.LONG))
                .addColumn(new ColumnBuilder("Amount", DataType.MONEY))
                .addColumn(new ColumnBuilder("DrCr", DataType.TEXT).setLengthInUnits(2))
                .addColumn(new ColumnBuilder("Narration", DataType.TEXT).setLengthInUnits(200))
                .toTable(db);
            Table items = new TableBuilder("BillItems")
                .addColumn(new ColumnBuilder("ItemID", DataType.LONG).setAutoNumber(true))
                .addColumn(new ColumnBuilder("BillNo", DataType.LONG))
                .addColumn(new ColumnBuilder("Item", DataType.TEXT).setLengthInUnits(60))
                .addColumn(new ColumnBuilder("Qty", DataType.DOUBLE))
                .addColumn(new ColumnBuilder("Unit", DataType.TEXT).setLengthInUnits(10))
                .addColumn(new ColumnBuilder("Rate", DataType.MONEY))
                .toTable(db);
            LocalDateTime day = LocalDateTime.of(2016, 4, 1, 0, 0);
            for (int bill = 1; bill <= 60; bill++) {
                day = day.plusDays(1 + rng.nextInt(20));
                boolean sale = rng.nextInt(10) < 7;
                BigDecimal total = BigDecimal.ZERO;
                int lines = 1 + rng.nextInt(3);
                for (int l = 0; l < lines; l++) {
                    double qty = 5 + rng.nextInt(200) + (rng.nextBoolean() ? 0.5 : 0);
                    BigDecimal rate = money(rng, 9000);
                    total = total.add(rate.multiply(BigDecimal.valueOf(qty)));
                    items.addRow(null, bill, ITEMS[rng.nextInt(ITEMS.length)], qty, UNITS[rng.nextInt(UNITS.length)], rate);
                }
                bills.addRow(bill, day, 1 + rng.nextInt(PARTIES.length), total.setScale(4, RoundingMode.HALF_UP),
                    sale ? "Dr" : "Cr", sale ? "Sale on credit" : "Purchase, cash paid");
            }
        }
    }

    static BigDecimal money(Random rng, int max) {
        return BigDecimal.valueOf(rng.nextInt(max * 100), 2).setScale(4);
    }
}
