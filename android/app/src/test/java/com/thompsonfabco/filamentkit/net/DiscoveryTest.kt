package com.thompsonfabco.filamentkit.net

import org.junit.Assert.assertEquals
import org.junit.Test

class DiscoveryTest {
    @Test fun bothTheNewAndTheOldServiceTypeAreBrowsedNewFirst() {
        assertEquals(listOf("_spoolwarden._tcp", "_filamentkit._tcp"), Discovery.SERVICE_TYPES)
    }

    @Test fun aHubFoundUnderBothTypesIsListedOnceAndOtherHubsStay() {
        val workshop = DiscoveredServer("Workshop Hub", "192.168.1.20", 8443)
        val sameUnderOldType = DiscoveredServer("Workshop Hub", "192.168.1.20", 8443)
        val garage = DiscoveredServer("Garage Hub", "192.168.1.30", 8443)
        assertEquals(listOf(workshop, garage), Discovery.uniqueServers(listOf(workshop, sameUnderOldType, garage)))
        assertEquals(listOf(garage, workshop), Discovery.uniqueServers(listOf(garage, sameUnderOldType, workshop)))
        assertEquals(emptyList<DiscoveredServer>(), Discovery.uniqueServers(emptyList()))
    }
}
