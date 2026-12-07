-- MySQL dump 10.13  Distrib 8.0.36, for Linux (x86_64)
--
-- Host: localhost    Database: kesari_wp
-- ------------------------------------------------------
-- Server version	8.0.36

/*!40101 SET @OLD_CHARACTER_SET_CLIENT=@@CHARACTER_SET_CLIENT */;
/*!50503 SET NAMES utf8mb4 */;
/*!40103 SET @OLD_TIME_ZONE=@@TIME_ZONE */;
/*!40103 SET TIME_ZONE='+00:00' */;

--
-- Table structure for table `wp_wc_orders`
--

DROP TABLE IF EXISTS `wp_wc_orders`;
CREATE TABLE `wp_wc_orders` (
  `id` bigint unsigned NOT NULL,
  `status` varchar(20) DEFAULT NULL,
  `currency` varchar(10) DEFAULT NULL,
  `total_amount` decimal(26,8) DEFAULT NULL,
  `customer_id` bigint unsigned DEFAULT NULL,
  `billing_email` varchar(320) DEFAULT NULL,
  `billing_name` varchar(200) DEFAULT NULL,
  `date_created_gmt` datetime DEFAULT NULL,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_520_ci;

LOCK TABLES `wp_wc_orders` WRITE;
/*!40000 ALTER TABLE `wp_wc_orders` DISABLE KEYS */;
INSERT INTO `wp_wc_orders` VALUES (1201,'wc-completed','INR','1299.00000000',228,'saisastry@example.com','Wahab Mander','2022-08-07 01:01:00'),(1202,'wc-completed','INR','299.00000000',252,'jeevikakrish@example.net','Amol Chaudry','2022-06-03 00:06:00'),(1203,'wc-completed','INR','349.00000000',101,'mbajwa@example.net','D\'Souza Ronith','2022-06-24 16:21:00'),(1204,'wc-refunded','INR','349.00000000',199,'rachitprakash@example.net','Jonathan Goel','2021-10-18 12:01:00'),(1205,'wc-completed','INR','1299.00000000',356,'issacgaurangi@example.com','Yahvi Buch','2021-09-27 05:41:00'),(1206,'wc-completed','INR','349.00000000',270,'sanya67@example.org','Janya Raval','2021-09-12 06:50:00'),(1207,'wc-completed','INR','349.00000000',258,'dipta12@example.org','Vansha Sabharwal','2022-11-30 23:41:00'),(1208,'wc-completed','INR','1299.00000000',16,'xsrinivas@example.org','D\'Souza Rohan','2021-04-22 11:17:00'),(1209,'wc-refunded','INR','349.00000000',252,'misrawishi@example.com','D\'Souza Isaac','2022-07-02 12:18:00'),(1210,'wc-refunded','INR','1299.00000000',198,'nagylekha@example.com','Shaurya Raja','2022-02-13 09:56:00'),(1211,'wc-completed','INR','349.00000000',56,'yastiyogi@example.net','D\'Souza Balhaar','2022-03-24 16:44:00'),(1212,'wc-completed','INR','349.00000000',101,'akshaytiwari@example.net','Girik Sem','2022-07-05 18:01:00'),(1213,'wc-completed','INR','698.00000000',395,'lalazad@example.com','D\'Souza Raagini','2022-05-03 05:48:00'),(1214,'wc-cancelled','INR','698.00000000',130,'lilamohanty@example.org','Yagnesh Parekh','2021-04-20 02:06:00'),(1215,'wc-completed','INR','1299.00000000',210,'xiti30@example.com','D\'Souza Tanay','2023-03-31 00:19:00'),(1216,'wc-completed','INR','898.00000000',108,'nachiket19@example.org','D\'Souza Siddharth','2021-10-06 16:58:00'),(1217,'wc-completed','INR','299.00000000',288,'dnatt@example.com','D\'Souza Lavanya','2023-02-02 12:30:00'),(1218,'wc-cancelled','INR','299.00000000',256,'gsachdev@example.org','D\'Souza Rachita','2022-09-25 01:34:00'),(1219,'wc-completed','INR','2598.00000000',352,'pradhanviraj@example.net','Adweta Viswanathan','2021-04-09 17:34:00'),(1220,'wc-completed','INR','2598.00000000',89,'kapursamar@example.org','Nilima Tara','2021-05-31 18:38:00'),(1221,'wc-completed','INR','2598.00000000',136,'duaishita@example.com','Rachit Dhillon','2022-08-31 19:00:00'),(1222,'wc-completed','INR','2598.00000000',53,'qarin52@example.net','Raghav Mital','2021-06-22 07:44:00'),(1223,'wc-completed','INR','1299.00000000',183,'oben@example.com','Mohammed Anand','2021-08-30 13:46:00'),(1224,'wc-cancelled','INR','299.00000000',158,'khannahamsini@example.com','D\'Souza Bimala','2021-09-04 03:38:00'),(1225,'wc-completed','INR','1299.00000000',279,'rajeshri78@example.net','Ayushman Narang','2021-06-09 06:44:00'),(1226,'wc-completed','INR','299.00000000',378,'asule@example.com','D\'Souza Kai','2022-04-14 06:00:00'),(1227,'wc-completed','INR','898.00000000',192,'balveer68@example.net','Ishani Sachdeva','2022-03-19 06:01:00'),(1228,'wc-processing','INR','349.00000000',308,'sparmer@example.org','Ati Sani','2022-05-20 07:45:00'),(1229,'wc-completed','INR','349.00000000',238,'vohrajacob@example.org','D\'Souza Saumya','2022-04-26 23:21:00'),(1230,'wc-cancelled','INR','598.00000000',342,'samraladli@example.net','Girik Mand','2022-01-21 07:40:00'),(1231,'wc-refunded','INR','598.00000000',263,'snehadave@example.org','Fitan Sabharwal','2022-09-06 13:26:00'),(1232,'wc-refunded','INR','598.00000000',342,'pranav12@example.net','D\'Souza Parth','2021-07-12 13:32:00'),(1233,'wc-completed','INR','449.00000000',43,'parthbansal@example.net','Sara Manda','2021-12-25 17:19:00'),(1234,'wc-processing','INR','449.00000000',108,'radhatella@example.com','D\'Souza Eiravati','2021-04-05 22:52:00'),(1235,'wc-refunded','INR','449.00000000',39,'vasana68@example.net','Sai Joshi','2021-11-16 15:07:00');
/*!40000 ALTER TABLE `wp_wc_orders` ENABLE KEYS */;
UNLOCK TABLES;

DROP TABLE IF EXISTS `wp_woocommerce_order_items`;
CREATE TABLE `wp_woocommerce_order_items` (
  `order_item_id` bigint unsigned NOT NULL AUTO_INCREMENT,
  `order_id` bigint unsigned NOT NULL,
  `order_item_name` text NOT NULL,
  `order_item_type` varchar(200) NOT NULL DEFAULT '',
  `qty` int NOT NULL,
  PRIMARY KEY (`order_item_id`),
  KEY `order_id` (`order_id`)
) ENGINE=InnoDB AUTO_INCREMENT=12400 DEFAULT CHARSET=utf8mb4;

LOCK TABLES `wp_woocommerce_order_items` WRITE;
INSERT INTO `wp_woocommerce_order_items` VALUES (12010,1201,'KN-KUM-30 x 1','line_item',1),(12020,1202,'KN-UBT-150 x 1','line_item',1),(12030,1203,'KN-ALO-100 x 1','line_item',1),(12040,1204,'KN-ALO-100 x 1','line_item',1),(12050,1205,'KN-KUM-30 x 1','line_item',1),(12060,1206,'KN-ALO-100 x 1','line_item',1),(12070,1207,'KN-ALO-100 x 1','line_item',1),(12080,1208,'KN-KUM-30 x 1','line_item',1),(12090,1209,'KN-ALO-100 x 1','line_item',1),(12100,1210,'KN-KUM-30 x 1','line_item',1),(12110,1211,'KN-ALO-100 x 1','line_item',1),(12120,1212,'KN-ALO-100 x 1','line_item',1),(12130,1213,'KN-ALO-100 x 2','line_item',2),(12140,1214,'KN-ALO-100 x 2','line_item',2),(12150,1215,'KN-KUM-30 x 1','line_item',1),(12160,1216,'KN-ONI-200 x 2','line_item',2),(12170,1217,'KN-UBT-150 x 1','line_item',1),(12180,1218,'KN-UBT-150 x 1','line_item',1),(12190,1219,'KN-KUM-30 x 2','line_item',2),(12200,1220,'KN-KUM-30 x 2','line_item',2),(12210,1221,'KN-KUM-30 x 2','line_item',2),(12220,1222,'KN-KUM-30 x 2','line_item',2),(12230,1223,'KN-KUM-30 x 1','line_item',1),(12240,1224,'KN-UBT-150 x 1','line_item',1),(12250,1225,'KN-KUM-30 x 1','line_item',1),(12260,1226,'KN-UBT-150 x 1','line_item',1),(12270,1227,'KN-ONI-200 x 2','line_item',2),(12280,1228,'KN-ALO-100 x 1','line_item',1),(12290,1229,'KN-ALO-100 x 1','line_item',1),(12300,1230,'KN-UBT-150 x 2','line_item',2),(12310,1231,'KN-UBT-150 x 2','line_item',2),(12320,1232,'KN-UBT-150 x 2','line_item',2),(12330,1233,'KN-ONI-200 x 1','line_item',1),(12340,1234,'KN-ONI-200 x 1','line_item',1),(12350,1235,'KN-ONI-200 x 1','line_item',1);
UNLOCK TABLES;
/*!40103 SET TIME_ZONE=@OLD_TIME_ZONE */;

-- Dump completed on 2023-04-02  2:10:11
