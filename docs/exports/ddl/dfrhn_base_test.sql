-- ===========================================================
-- 数据库: dfrhn_base_test
-- 导出时间: 2026-09-20 16:40:55
-- 字符集: utf8mb4 / 排序规则: utf8mb4_general_ci
-- ===========================================================

CREATE DATABASE IF NOT EXISTS `dfrhn_base_test`
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE general_ci;
USE `dfrhn_base_test`;


-- BASE TABLE: `base_airline`  (航空公司表)
CREATE TABLE `base_airline` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `CODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '航空公司代码',
  `NAME` varchar(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '航空公司名称',
  `STATUS` smallint NOT NULL DEFAULT '1' COMMENT '状态（-1:归档 0:停用, 1:启用, 2:新增）',
  PRIMARY KEY (`ID`),
  KEY `INX_CODE` (`CODE`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='航空公司表';

-- BASE TABLE: `base_airline_delivery_point`  (航空公司提货点表)
CREATE TABLE `base_airline_delivery_point` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `AIRLINE_CODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '航空公司编码',
  `DEPARTURE_HALL_NAME` varchar(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '出发厅名称',
  `DELIVERY_POINT_CODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '提货点编码',
  `STATUS` smallint NOT NULL DEFAULT '1' COMMENT '状态（-1:归档 0:停用, 1:启用, 2:新增）',
  PRIMARY KEY (`ID`),
  KEY `INX_AIRLINE_CODE_DELIVERY_POINT_CODE` (`AIRLINE_CODE`,`DELIVERY_POINT_CODE`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='航空公司提货点表';

-- BASE TABLE: `base_corporation`  (公司表)
CREATE TABLE `base_corporation` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '名称',
  `SHORT_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '简称',
  `CODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '编码',
  `CONTACT_PHONE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '联系电话',
  `LOGO_URL` varchar(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT 'LOGO',
  `HOMEPAGE` varchar(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '主页',
  `EMAIL` varchar(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '邮箱',
  `ADDRESS` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '详细地址信息',
  `DESCRIPTION` text CHARACTER SET utf8mb4 COLLATE utf8mb4_bin COMMENT '描述',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='公司表';

-- BASE TABLE: `base_currency`  (币种定义表)
CREATE TABLE `base_currency` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `CODE` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '币种编码',
  `NAME` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '币种名称',
  `NC_CODE` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT 'NC币种编码',
  `SIGN` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '币种符号',
  `STATUS` smallint NOT NULL COMMENT '状态（0 停用，1 启用，-1归档）',
  `OUTER_ID` varchar(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '外部系统ID',
  PRIMARY KEY (`ID`),
  KEY `INX_CODE` (`CODE`),
  KEY `INX_NAME` (`NAME`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='币种定义表';

-- BASE TABLE: `base_delivery_point`  (提货地点定义表)
CREATE TABLE `base_delivery_point` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `CODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '提货地点编码',
  `NAME` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '提货地点名称',
  `SHORT_NAME` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '简称',
  `LIMIT_TIME` int DEFAULT NULL COMMENT '提货时间',
  `HS_CODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '主管海关',
  `MEMBER_TRIP_TYPE` varchar(4) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '顾客行程类型',
  `GUARANTEE_LIMIT_TIME` int DEFAULT NULL COMMENT '即购即提时间限制',
  `OFFSHORE_PORT_CODE` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '离岛口岸编码',
  `PRINT_NOTE` text CHARACTER SET utf8mb4 COLLATE utf8mb4_bin COMMENT '打印须知',
  `ECOMMERCE_ID` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '电商ID',
  `CHECKED` smallint DEFAULT '0' COMMENT '是否认证核验（0：否 1：是）',
  `CAN_PICKUP_NFC` smallint DEFAULT '0' COMMENT '核验不通过是否允许提货（0：否 1：是）',
  `AIRPORT_TERMINAL` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '航站楼',
  `EXPIRATION_TIME` date DEFAULT NULL COMMENT '过期时间',
  `STATUS` smallint NOT NULL DEFAULT '1' COMMENT '状态（0 停用，1 启用，-1归档）',
  `DELIVERY_POINT_TAG` varchar(100) COLLATE utf8mb4_bin DEFAULT NULL COMMENT '提货地点标签，用于匹配航班出发地',
  PRIMARY KEY (`ID`),
  KEY `INX_CODE` (`CODE`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='提货地点定义表';

-- BASE TABLE: `base_delivery_rule`  (提货规则表)
CREATE TABLE `base_delivery_rule` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `DELIVERY_POINT_CODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '提货点编码',
  `MALL_CODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '门店编码',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `MALL_NAME` varchar(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '门店名称',
  `DELIVERY_TIME_INTERVAL` smallint DEFAULT NULL COMMENT '提货时间间隔',
  `DEPARTURE_TIME_MORROW` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '次日离岛时间',
  `DELIVERY_WAY_CAN_USE` varchar(30) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '可用提货方式: 机场:Y,邮寄:Y,返岛:Y',
  `STATUS` smallint DEFAULT '1' COMMENT '状态（-1:归档 0:停用, 1:启用, 2:新增）',
  `TICKET_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '不可用的车票类型:1:旅客,2:小车,3:客车,4:货车,5:板车',
  PRIMARY KEY (`ID`),
  KEY `INX_DELIVERY_POINT_CODE` (`DELIVERY_POINT_CODE`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='提货规则表';

-- BASE TABLE: `base_delivery_way`  (提货方式定义表)
CREATE TABLE `base_delivery_way` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `CODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '提货方式编码',
  `NAME` varchar(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '提货方式名称',
  `MALL_ID` bigint DEFAULT NULL COMMENT '门店ID',
  `MALL_NAME` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '门店名称',
  `STATUS` smallint NOT NULL COMMENT '状态（0 停用，1 启用，-1归档）',
  PRIMARY KEY (`ID`),
  KEY `INX_CODE` (`CODE`),
  KEY `INX_MALL_ID` (`MALL_ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='提货方式定义表';

-- BASE TABLE: `base_dept`  (部门表)
CREATE TABLE `base_dept` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `NAME` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '部门名称',
  `FULL_NAME` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '部门全称',
  `CODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '部门编码',
  `DEPT_LEVEL` int NOT NULL DEFAULT '1' COMMENT '部门层级',
  `IS_SETTLE_DEPT` smallint NOT NULL DEFAULT '0' COMMENT '是否销售部门: 0:否 1:是',
  `DESCRIPTION` varchar(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '备注',
  `SALE_MODE` smallint NOT NULL DEFAULT '0' COMMENT '销售模式 0-离岛售卖 1-离境售卖',
  `WMS_ADDRESS_CODE` varchar(30) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT 'WMS库存地点',
  `LEAF_LEVEL` smallint NOT NULL DEFAULT '0' COMMENT '是否末级部门: 0:否 1:是',
  `SORT_ORDER` int NOT NULL DEFAULT '0' COMMENT '数字越大排序越靠前',
  `STATUS` smallint NOT NULL DEFAULT '1' COMMENT '状态（0.停用,1.正常,-1.归档）',
  `PARENT_ID` bigint NOT NULL COMMENT '父部门ID',
  `OUTER_ID` varchar(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '外部系统ID',
  `DEPT_CHAIN_IDS` varchar(512) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '部门链条ID集合',
  `IS_ESL_DEPT` smallint DEFAULT '0' COMMENT '是否推送电子价签: 0否 1是',
  PRIMARY KEY (`ID`),
  KEY `INDEX_MALL_ID_STATUS` (`MALL_ID`,`STATUS`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='部门表';

-- BASE TABLE: `base_flight`  (航班表)
CREATE TABLE `base_flight` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `SERIAL_NO` varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '序列号',
  `TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL DEFAULT 'OUTLYING_ISLAND' COMMENT '航班类型:01-离境 02-离岛 03-其他 默认离岛',
  `TRAVEL_MODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT 'AIRLINER' COMMENT '出行方式',
  `FLIGHT_NO` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '航班号',
  `AIRLINE_COMPANY_ID` bigint DEFAULT NULL COMMENT '航空公司ID',
  `AIRLINE_COMPANY_NAME` varchar(80) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '航空公司名称',
  `DEFAULT_DEPARTURE_TIME` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '默认起飞时间',
  `DEPARTURE_TIME` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '起飞时间',
  `DELIVERY_POINT_CODE` varchar(20) COLLATE utf8mb4_bin DEFAULT NULL COMMENT '提货地点代码',
  `DELIVERY_POINT_NAME` varchar(20) COLLATE utf8mb4_bin DEFAULT NULL COMMENT '提货地点名称',
  `DESTINATION` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '目的地',
  `AIRCRAFT_TYPE` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '机型',
  `DESCRIPTION` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '备注',
  `CHECKED` smallint DEFAULT '1' COMMENT '是否认证核验（0：否 1：是）',
  `SUNDAY` smallint DEFAULT '1' COMMENT '周日是否起飞(0：否 1：是 -1 未知)',
  `MONDAY` smallint DEFAULT '1' COMMENT '周一是否起飞',
  `TUESDAY` smallint DEFAULT '1' COMMENT '周二是否起飞',
  `WEDNESDAY` smallint DEFAULT '1' COMMENT '周三是否起飞',
  `THURSDAY` smallint DEFAULT '1' COMMENT '周四是否起飞',
  `FRIDAY` smallint DEFAULT '1' COMMENT '周五是否起飞',
  `SATURDAY` smallint DEFAULT '1' COMMENT '周六是否起飞',
  `STOPOVER` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '经停',
  `CHARTER_FLIGHT_DATE` date DEFAULT NULL COMMENT '包机日期',
  `STATUS` smallint NOT NULL DEFAULT '1' COMMENT '状态（-1:归档 0:停用, 1:启用, 2:新增）',
  `MALL_ID` bigint DEFAULT NULL COMMENT '门店ID',
  `MALL_CODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '门店编码',
  `MALL_NAME` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '门店名称',
  PRIMARY KEY (`ID`),
  KEY `INX_FLIGHT_NO` (`FLIGHT_NO`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='航班表';

-- BASE TABLE: `base_mall`  (门店表)
CREATE TABLE `base_mall` (
  `ID` bigint NOT NULL COMMENT 'ID',
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `NAME` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '名称',
  `SHORT_NAME` varchar(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '简称',
  `CODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '编码',
  `ESTABLISHED_DATE` date NOT NULL COMMENT '开业日期',
  `CONTACT_PHONE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '联系电话',
  `ADDRESS` varchar(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '详细地址信息',
  `IMAGE_URL` varchar(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '门店图片。可以存放多张照片，以分号隔开',
  `SORT_ORDER` int NOT NULL DEFAULT '0' COMMENT '数字越大排序越靠前',
  `STATUS` smallint DEFAULT '1' COMMENT '状态（0.停用,1.正常,-1.归档）',
  `DESCRIPTION` text CHARACTER SET utf8mb4 COLLATE utf8mb4_bin COMMENT '描述',
  `CURRENCY_ID` bigint DEFAULT NULL COMMENT '币种ID',
  `OUTER_ID` varchar(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '外部ID',
  `REGULATORY_AREA_CODE` varchar(8) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '监管区代码',
  `DUTY_FREE_TYPE` varchar(20) COLLATE utf8mb4_bin DEFAULT NULL COMMENT '门店免税属性(ISLAND_EXIT:离岛,BORDER_EXIT:离境,PORT:口岸,DAILY_GOODS:日销品)',
  `REGION_TYPE` varchar(30) COLLATE utf8mb4_bin DEFAULT NULL COMMENT '地区类型',
  `CONT_SUBJECT` varchar(100) COLLATE utf8mb4_bin DEFAULT NULL COMMENT '结算主体',
  `CONT_SUBJECT_NAME` varchar(100) COLLATE utf8mb4_bin DEFAULT NULL COMMENT '结算主体名称',
  `TRACK_CODE` varchar(20) COLLATE utf8mb4_bin DEFAULT NULL COMMENT '赛道代码',
  `TRACK_NAME` varchar(100) COLLATE utf8mb4_bin DEFAULT NULL COMMENT '赛道名称',
  PRIMARY KEY (`ID`),
  KEY `INX_CODE` (`CODE`),
  KEY `INX_SORT_ORDER` (`SORT_ORDER`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='门店表';

-- BASE TABLE: `base_mall_back_20260825`
CREATE TABLE `base_mall_back_20260825` (
  `ID` bigint NOT NULL COMMENT 'ID',
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `NAME` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '名称',
  `SHORT_NAME` varchar(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '简称',
  `CODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '编码',
  `ESTABLISHED_DATE` date NOT NULL COMMENT '开业日期',
  `CONTACT_PHONE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '联系电话',
  `ADDRESS` varchar(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '详细地址信息',
  `IMAGE_URL` varchar(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '门店图片。可以存放多张照片，以分号隔开',
  `SORT_ORDER` int NOT NULL DEFAULT '0' COMMENT '数字越大排序越靠前',
  `STATUS` smallint DEFAULT '1' COMMENT '状态（0.停用,1.正常,-1.归档）',
  `DESCRIPTION` text CHARACTER SET utf8mb4 COLLATE utf8mb4_bin COMMENT '描述',
  `CURRENCY_ID` bigint DEFAULT NULL COMMENT '币种ID',
  `OUTER_ID` varchar(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '外部ID',
  `REGULATORY_AREA_CODE` varchar(8) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '监管区代码',
  `DUTY_FREE_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '门店免税属性(ISLAND_EXIT:离岛,BORDER_EXIT:离境,PORT:口岸,DAILY_GOODS:日销品)',
  `REGION_TYPE` varchar(30) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '地区类型',
  `CONT_SUBJECT` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '结算主体',
  `CONT_SUBJECT_NAME` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '结算主体名称'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- BASE TABLE: `base_mall_currency_exchange_rate`  (门店币种汇率表)
CREATE TABLE `base_mall_currency_exchange_rate` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `CURRENCY_ID` bigint NOT NULL COMMENT '币种ID',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `MALL_NAME` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '门店名称',
  `EXCHANGE_RATE` decimal(16,4) NOT NULL COMMENT '汇率',
  `STATUS` smallint NOT NULL DEFAULT '1' COMMENT '状态（-1:归档 0:停用, 1:启用, 2:新增）',
  `OUTER_ID` varchar(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '外部系统ID',
  PRIMARY KEY (`ID`),
  KEY `INX_MALL_ID_CURRENCY_ID` (`MALL_ID`,`CURRENCY_ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='门店币种汇率表';

-- BASE TABLE: `base_mall_trace_code_segment`  (门店溯源码号段表)
CREATE TABLE `base_mall_trace_code_segment` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) DEFAULT NULL COMMENT '更新人姓名',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `MALL_NAME` varchar(100) NOT NULL COMMENT '门店名称',
  `MALL_CODE` varchar(20) NOT NULL COMMENT '门店代码',
  `START_SEGMENT` bigint NOT NULL COMMENT '开始号段',
  `END_SEGMENT` bigint NOT NULL COMMENT '结束号段',
  `STATUS` smallint NOT NULL DEFAULT '1' COMMENT '状态（-1:归档 0:停用, 1:启用, 2:新增）',
  PRIMARY KEY (`ID`),
  KEY `IDX_MALL_ID` (`MALL_ID`),
  KEY `IDX_MALL_CODE` (`MALL_CODE`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='门店溯源码号段表';

-- BASE TABLE: `base_nationality`  (国籍表)
CREATE TABLE `base_nationality` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `CHINESE_NAME` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '中文名称',
  `ENGLISH_NAME` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '英文名称',
  `SEQUENCE_NO` int DEFAULT NULL COMMENT '输入的排序号',
  `STATUS` smallint DEFAULT '1' COMMENT '状态（-1:归档 0:停用, 1:启用, 2:新增）',
  `DESCRIPTION` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '备注',
  `NATIONALITY_TYPE` smallint DEFAULT NULL,
  `OUTER_ID` varchar(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '外部系统ID',
  `CODE` varchar(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '简码',
  PRIMARY KEY (`ID`),
  KEY `INX_CHINESE_NAME` (`CHINESE_NAME`),
  KEY `INX_SEQUENCE_NO` (`SEQUENCE_NO`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='国籍表';

-- BASE TABLE: `base_pay_channel`  (支付方式通道)
CREATE TABLE `base_pay_channel` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人姓名',
  `CODE` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '通道代码',
  `NAME` varchar(40) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '通道名称',
  `ALIAS_NAME` varchar(60) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '别名',
  `PACKAGE_NAME` varchar(100) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '包名',
  `VERSION` varchar(30) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '通道自定义版本',
  `STATUS` smallint NOT NULL DEFAULT '1' COMMENT '状态（0.停用,1.正常）',
  `TYPE` varchar(10) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '通道调用类型',
  `CONTENT` text COLLATE utf8mb4_unicode_ci COMMENT '参数JSON数据',
  `LEAF_LEVEL` smallint NOT NULL DEFAULT '0' COMMENT '末级标记',
  `PAY_TYPE_CODE` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '支付通道类型',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='支付方式通道';

-- BASE TABLE: `base_pay_channel_property`  (支付通道属性)
CREATE TABLE `base_pay_channel_property` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人姓名',
  `PAY_CHANNEL_ID` bigint NOT NULL COMMENT '通道ID',
  `PROPERTY_KEY` varchar(40) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '属性键',
  `PROPERTY_VALUE` varchar(10000) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '属性值',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='支付通道属性';

-- BASE TABLE: `base_regulatory_area`  (监管区表)
CREATE TABLE `base_regulatory_area` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人姓名',
  `NAME` varchar(100) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '名称',
  `CODE` varchar(20) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '编码',
  `STATUS` smallint DEFAULT '1' COMMENT '状态（0.停用,1.正常,-1.归档）',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='监管区表';

-- BASE TABLE: `base_return_to_island_point`  (返岛提货点表)
CREATE TABLE `base_return_to_island_point` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `MALL_ID` bigint DEFAULT NULL COMMENT '门店ID',
  `MALL_NAME` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '门店名称',
  `CODE` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '返岛提货点编码',
  `NAME` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '返岛提货点名称',
  `STATUS` smallint DEFAULT '1' COMMENT '状态（-1:归档 0:停用, 1:启用, 2:新增）',
  `DESCRIPTION` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '备注',
  PRIMARY KEY (`ID`),
  KEY `INX_MALL_ID` (`MALL_ID`),
  KEY `INX_CODE` (`CODE`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='返岛提货点表';

-- BASE TABLE: `base_store`  (柜组表)
CREATE TABLE `base_store` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '名称',
  `FULL_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '全称',
  `CODE` varchar(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '编码',
  `SALE_MODE` smallint NOT NULL DEFAULT '0' COMMENT '销售模式 0-离岛售卖 1-离境售卖',
  `WMS_ADDRESS_CODE` varchar(30) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT 'WMS库存地点',
  `IS_SETTLE_DEPT` smallint NOT NULL DEFAULT '0' COMMENT '是否销售部门: 0:否 1:是',
  `DESCRIPTION` varchar(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '备注',
  `SORT_ORDER` int NOT NULL DEFAULT '0' COMMENT '数字越大排序越靠前',
  `STATUS` smallint DEFAULT '1' COMMENT '状态（0.停用,1.正常,-1.归档）',
  `IS_ESL_DEPT` smallint DEFAULT NULL COMMENT '是否是ESL提货点',
  PRIMARY KEY (`ID`),
  KEY `INX_CODE` (`CODE`),
  KEY `INX_MALL_ID` (`MALL_ID`),
  KEY `INX_SORT_ORDER` (`SORT_ORDER`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='柜组表';

-- BASE TABLE: `base_store_trace_code_segment`  (门店溯源码号段)
CREATE TABLE `base_store_trace_code_segment` (
  `ID` bigint NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `TENANT_ID` bigint DEFAULT NULL COMMENT '租户ID',
  `CREATE_TIME` datetime DEFAULT NULL COMMENT '创建时间',
  `CREATOR_ID` bigint DEFAULT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(50) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人姓名',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '更新时间',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(50) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人姓名',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `MALL_NAME` varchar(100) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '门店名称',
  `MALL_CODE` varchar(20) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '门店代码',
  `START_SEGMENT` bigint NOT NULL COMMENT '开始号段',
  `END_SEGMENT` bigint NOT NULL COMMENT '结束号段',
  `STATUS` smallint DEFAULT '1' COMMENT '状态（-1:归档 0:停用, 1:启用, 2:新增）',
  PRIMARY KEY (`ID`),
  KEY `idx_mall_id` (`MALL_ID`),
  KEY `idx_mall_code` (`MALL_CODE`),
  KEY `idx_status` (`STATUS`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='门店溯源码号段';

-- BASE TABLE: `base_supplier`  (供应商定义)
CREATE TABLE `base_supplier` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人姓名',
  `CODE` varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '供应商代码',
  `NAME` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '供应商名称',
  `NAME_ENG` varchar(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '供应商英文名称',
  `ABBREVIATION` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '缩写',
  `PY_CODE` varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '商户拼音码',
  `CORPORATE` varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '法人',
  `LANDLINE` varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '公司号码',
  `PHONE_NUMBER` varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '电话号',
  `CONTACT_NAME` varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '联系人名称',
  `CONTACT_POSITION` varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '联系人职务',
  `REMARK` varchar(500) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '备注',
  `STATUS` smallint DEFAULT '1' COMMENT '状态（0.停用,1.正常,-1.归档）',
  `OUTER_ID` varchar(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '外部ID',
  `SUPPLIER_TYPE` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '供应商类型（潜在供应商/正式供应商）',
  `POSTAL_CODE` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '邮编',
  `ADDRESS` varchar(200) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '地址',
  `BANK_NAME` varchar(100) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '开户行',
  `BANK_ACCOUNT` varchar(50) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '开户行账号',
  `FAX` varchar(50) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '传真号',
  `REGION_ID` bigint DEFAULT NULL COMMENT '地区ID（关联POS_REGION）',
  `REGION_NAME` varchar(100) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '地区名称',
  PRIMARY KEY (`ID`),
  KEY `INX_CODE` (`CODE`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='供应商定义';

-- BASE TABLE: `base_work_shift`  (工作班次表)
CREATE TABLE `base_work_shift` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `CODE` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '班次编码',
  `NAME` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '班次名称',
  `DESCRIPTION` varchar(50) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '班次描述',
  `START_TIME` varchar(11) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '开始时间',
  `END_TIME` varchar(11) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '结束时间',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `MALL_NAME` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '门店名称',
  `STATUS` smallint NOT NULL COMMENT '状态（0 停用，1 启用，-1归档）',
  PRIMARY KEY (`ID`),
  KEY `INX_MALL_ID` (`MALL_ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='工作班次表';

-- BASE TABLE: `cash_remittance_record`  (收银缴款记录)
CREATE TABLE `cash_remittance_record` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人姓名',
  `RECORD_NO` varchar(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '缴款单号',
  `REMITTANCE_DATE` date NOT NULL COMMENT '记账日期',
  `POS_ID` bigint NOT NULL COMMENT '收款台ID',
  `POS_NO` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '收款台号',
  `POS_USER_ID` bigint NOT NULL COMMENT '收款员ID',
  `POS_USER_CODE` varchar(12) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '收款员代码',
  `POS_USER_NAME` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '收款员名称',
  `MALL_ID` bigint NOT NULL COMMENT 'MALL_ID',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='收银缴款记录';

-- BASE TABLE: `cash_remittance_record_item`  (收银缴款记录明细)
CREATE TABLE `cash_remittance_record_item` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人姓名',
  `RECORD_ID` bigint NOT NULL COMMENT '缴款单号',
  `PAY_MODE_ID` bigint NOT NULL COMMENT '支付方式ID',
  `PAY_MODE_NAME` varchar(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '支付方式名称',
  `AMOUNT` decimal(15,4) NOT NULL COMMENT '缴款金额',
  `MALL_ID` bigint NOT NULL COMMENT 'MALL_ID',
  `FOREIGN_CURRENCY_EXCHANGE_RATE` decimal(15,4) NOT NULL COMMENT '汇率',
  `CURRENCY_ID` bigint NOT NULL COMMENT 'CURRENCY_ID',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='收银缴款记录明细';

-- BASE TABLE: `hx_invoice_order`  (航信发票订单关联表（推送时一对多）)
CREATE TABLE `hx_invoice_order` (
  `ID` bigint NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `INVOICE_ID` bigint NOT NULL COMMENT '关联 HX_INVOICE.ID',
  `REQUEST_ID` varchar(32) DEFAULT NULL COMMENT '请求流水号',
  `ORDER_NO` varchar(32) DEFAULT NULL COMMENT '订单号',
  `ORDER_STATUS` varchar(2) DEFAULT NULL COMMENT '订单状态（4=未提交/7=成功/8=失败/9=已提交未开票/10=已作废/11=已红冲全/12=已红冲部分）',
  `PROCESSED_MARK` varchar(2) DEFAULT NULL COMMENT '订单拆合标识（00=正常/01=已作废/02=拆分/03=合并/04=已拆分/05=已合并）',
  `ORIGINAL_INVOICE_TYPE` varchar(3) DEFAULT NULL COMMENT '原发票类型',
  `ORIGINAL_INVOICE_CODE` varchar(12) DEFAULT NULL COMMENT '原发票代码',
  `ORIGINAL_INVOICE_NO` varchar(20) DEFAULT NULL COMMENT '原发票号码',
  `ORIGINAL_ISSUE_DATE` varchar(14) DEFAULT NULL COMMENT '原开票日期 YYYYMMDDHHMMSS',
  `INFO_FORM_NUM` varchar(32) DEFAULT NULL COMMENT '信息表编号',
  `ORIGINAL_ORDER_NO` varchar(32) DEFAULT NULL COMMENT '原订单号码',
  `CREATE_TIME` datetime DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `UPDATE_TIME` datetime DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '修改时间',
  PRIMARY KEY (`ID`),
  KEY `IDX_INVOICE_ID` (`INVOICE_ID`),
  KEY `IDX_REQUEST_ID` (`REQUEST_ID`),
  KEY `IDX_ORDER_NO` (`ORDER_NO`),
  KEY `IDX_MALL_INVOICE` (`MALL_ID`,`INVOICE_ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb3 COMMENT='航信发票订单关联表（推送时一对多）';

-- BASE TABLE: `s_brand`  (品牌定义)
CREATE TABLE `s_brand` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '名称',
  `PINYIN_CODE` varchar(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '拼音码',
  `STATUS` smallint NOT NULL DEFAULT '0' COMMENT '状态：0备选，1合作，2淘汰',
  `ENG_NAME` varchar(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '英文名称',
  `DESCRIPTION` varchar(500) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '品牌介绍(introduction)',
  `SORT_ORDER` int DEFAULT '0' COMMENT '数字越大排序越靠前',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='品牌定义';

-- BASE TABLE: `sequence_config`  (序列配置表)
CREATE TABLE `sequence_config` (
  `TENANT_ID` int DEFAULT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `NAME` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '名称',
  `CODE` varchar(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '编码',
  `GEN_WAY` varchar(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '生成方式',
  `SEQ_LENGTH` smallint NOT NULL DEFAULT '10' COMMENT '长度',
  `SKIP_FOUR` smallint NOT NULL DEFAULT '1' COMMENT '是否跳过4',
  `PREFIX` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '前缀',
  `SUFFIX` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '后缀',
  `TIME_IDENTIFICATION` varchar(10) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '时间标识',
  `CURRENT_VALUE` bigint NOT NULL DEFAULT '0' COMMENT '会员ID',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='序列配置表';
